-- Ожидаемые идентификаторы выбираются только на эталоне.
CREATE FUNCTION pg_temp.scenario_fixture()
RETURNS TABLE (
    order_id bigint, payment_ids bigint[], mixed_account_id bigint,
    operation_ids bigint[], empty_account_id bigint
)
LANGUAGE sql AS $fixture$
    WITH selected_order AS (
        SELECT o.id FROM public.orders o JOIN public.payments p ON p.order_id = o.id
        WHERE o.status = 'paid_closed'
        GROUP BY o.id
        HAVING COUNT(*) > 1 AND COUNT(*) FILTER (WHERE p.status = 'posted') > 0
        ORDER BY o.id LIMIT 1
    ), mixed_account AS (
        SELECT t.account_id FROM public.transactions t GROUP BY t.account_id
        HAVING BOOL_OR(t.status = 'posted') AND BOOL_OR(t.status <> 'posted')
        ORDER BY t.account_id LIMIT 1
    ), empty_statement AS (
        SELECT a.id FROM public.accounts a
        WHERE NOT EXISTS (
            SELECT FROM public.transactions t WHERE t.account_id = a.id AND t.status = 'posted'
        )
        ORDER BY a.id LIMIT 1
    )
    SELECT o.id, ARRAY(SELECT p.id FROM public.payments p
                      WHERE p.order_id = o.id AND p.status = 'posted' ORDER BY p.id),
           a.account_id, ARRAY(SELECT t.id FROM public.transactions t
                              WHERE t.account_id = a.account_id AND t.status = 'posted' ORDER BY t.id),
           e.id
    FROM selected_order o CROSS JOIN mixed_account a CROSS JOIN empty_statement e;
$fixture$;

CREATE FUNCTION pg_temp.scenario_t1(selected_id bigint)
RETURNS TABLE (object_id bigint, posted_ids bigint[], posted_count bigint)
LANGUAGE sql AS $scenario$
    SELECT o.id, COALESCE(ARRAY_AGG(p.id ORDER BY p.id) FILTER (WHERE p.id IS NOT NULL), '{}'),
           COUNT(p.id)
    FROM public.orders o LEFT JOIN public.payments p ON p.order_id = o.id AND p.status = 'posted'
    WHERE o.id = selected_id AND o.status = 'paid_closed'
    GROUP BY o.id;
$scenario$;

CREATE FUNCTION pg_temp.scenario_t2(selected_id bigint)
RETURNS TABLE (object_id bigint, posted_ids bigint[], posted_count bigint)
LANGUAGE sql AS $scenario$
    SELECT a.id, COALESCE(ARRAY_AGG(t.id ORDER BY t.id) FILTER (WHERE t.id IS NOT NULL), '{}'),
           COUNT(t.id)
    FROM public.accounts a LEFT JOIN public.transactions t ON t.account_id = a.id AND t.status = 'posted'
    WHERE a.id = selected_id
    GROUP BY a.id;
$scenario$;

-- CALL выполняется отдельно в режиме autocommit. ROLLBACK завершает
-- транзакцию сценария, а проверка восстановления читается в следующей.
CREATE PROCEDURE pg_temp.scenario_t3(IN selected_id bigint, INOUT outcome jsonb)
LANGUAGE plpgsql AS $scenario$
DECLARE
    before_balance numeric(14,2);
    updated_balance numeric(14,2);
    restored_balance numeric(14,2);
    inserted_id bigint;
    inserted_exists boolean;
    removed boolean;
    debit_or_credit constant numeric(14,2) := 10.00;
BEGIN
    SELECT balance INTO STRICT before_balance FROM public.accounts WHERE id = selected_id FOR UPDATE;
    INSERT INTO public.transactions (account_id, occurred_at, amount, status)
    SELECT id, opened_at::timestamp AT TIME ZONE 'UTC', debit_or_credit, 'posted'
    FROM public.accounts WHERE id = selected_id
    RETURNING id INTO STRICT inserted_id;
    UPDATE public.accounts SET balance = balance + debit_or_credit WHERE id = selected_id;
    SELECT balance INTO STRICT updated_balance FROM public.accounts WHERE id = selected_id;
    SELECT EXISTS (
        SELECT FROM public.transactions t JOIN public.accounts a ON a.id = t.account_id
        WHERE t.id = inserted_id AND t.account_id = selected_id AND t.status = 'posted'
          AND t.amount = debit_or_credit
          AND t.occurred_at = (a.opened_at::timestamp AT TIME ZONE 'UTC')
    ) INTO inserted_exists;
    ROLLBACK;
    SELECT balance INTO STRICT restored_balance FROM public.accounts WHERE id = selected_id;
    SELECT NOT EXISTS (SELECT FROM public.transactions WHERE id = inserted_id) INTO removed;
    outcome := jsonb_build_object(
        'account_id', selected_id, 'transaction_id', inserted_id, 'inserted_exists', inserted_exists,
        'balance_before', before_balance::text, 'balance_updated', updated_balance::text,
        'balance_restored', restored_balance::text, 'delta', (updated_balance - before_balance)::text,
        'transaction_absent_after_rollback', removed,
        'passed', inserted_exists AND updated_balance - before_balance = debit_or_credit
                  AND removed AND restored_balance = before_balance
    );
END;
$scenario$;
