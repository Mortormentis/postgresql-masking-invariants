-- Отдельные вызовы CALL из autocommit завершают каждое вмешательство ROLLBACK.
CREATE PROCEDURE pg_temp.fault_control(IN rule text, INOUT outcome jsonb, IN assert_pass boolean DEFAULT false)
LANGUAGE plpgsql AS $fault$
DECLARE
    target_id bigint;
    intervention text;
    total_before bigint;
    total_injected bigint;
    total_restored bigint;
    summary_before bigint;
    summary_injected bigint;
    summary_restored bigint;
    found_expected boolean;
    summary_expected boolean;
    state text;
    constraint_name text;
    passed boolean;
BEGIN
    SELECT COUNT(*) INTO total_before FROM public.invariant_details;
    SELECT SUM(violation_count) INTO summary_before FROM public.invariant_summary HAVING COUNT(*) = 6;
    IF total_before <> 0 OR summary_before IS DISTINCT FROM 0::bigint THEN
        RAISE EXCEPTION 'До вмешательства % сводка или список нарушений не подтверждает чистый эталон', rule;
    END IF;

    CASE rule
        WHEN 'I1' THEN
            intervention := 'Дата закрытия за день до открытия';
            UPDATE public.orders SET closed_at = opened_at - 1
            WHERE id = (SELECT MIN(id) FROM public.orders
                        WHERE status IN ('closed', 'paid_closed') AND closed_at IS NOT NULL)
            RETURNING id INTO STRICT target_id;
        WHEN 'I2' THEN
            intervention := 'Итог оплаченного заказа увеличен на 0.01';
            UPDATE public.orders SET total = total + 0.01
            WHERE id = (SELECT MIN(id) FROM public.orders WHERE status = 'paid_closed')
            RETURNING id INTO STRICT target_id;
        WHEN 'I3' THEN
            intervention := 'У завершённого заказа удалена дата закрытия';
            UPDATE public.orders SET closed_at = NULL
            WHERE id = (SELECT MIN(id) FROM public.orders
                        WHERE status IN ('closed', 'paid_closed') AND closed_at IS NOT NULL)
            RETURNING id INTO STRICT target_id;
        WHEN 'I4' THEN
            intervention := 'Проведённая операция за секунду до открытия счёта';
            UPDATE public.transactions t
            SET occurred_at = (a.opened_at::timestamp AT TIME ZONE 'UTC') - INTERVAL '1 second'
            FROM public.accounts a
            WHERE a.id = t.account_id AND t.id = (
                SELECT MIN(id) FROM public.transactions WHERE status = 'posted'
            )
            RETURNING t.id INTO STRICT target_id;
        WHEN 'I5' THEN
            intervention := 'Возраст клиента увеличен на год';
            UPDATE public.customers SET age_years = age_years + 1
            WHERE id = (SELECT MIN(id) FROM public.customers)
            RETURNING id INTO STRICT target_id;
        WHEN 'I6' THEN
            intervention := 'Текущий баланс счёта увеличен на 0.01';
            UPDATE public.accounts SET balance = balance + 0.01
            WHERE id = (SELECT MIN(id) FROM public.accounts)
            RETURNING id INTO STRICT target_id;
        WHEN 'CHECK' THEN
            intervention := 'Попытка записать возраст -1 при активном CHECK';
            SELECT MIN(id) INTO target_id FROM public.customers;
            IF target_id IS NULL THEN
                RAISE EXCEPTION 'Для контроля CHECK требуется клиент';
            END IF;
            BEGIN
                UPDATE public.customers SET age_years = -1 WHERE id = target_id;
            EXCEPTION WHEN check_violation THEN
                GET STACKED DIAGNOSTICS state = RETURNED_SQLSTATE, constraint_name = CONSTRAINT_NAME;
            END;
        ELSE
            RAISE EXCEPTION 'Неизвестный контроль: %', rule;
    END CASE;
    SELECT COUNT(*), COALESCE(BOOL_OR(invariant_id = rule AND object_id = target_id), false)
    INTO total_injected, found_expected
    FROM public.invariant_details;
    SELECT SUM(violation_count), COALESCE(BOOL_OR(invariant_id = rule AND violation_count = 1 AND result = 'FAIL'), false)
    INTO summary_injected, summary_expected
    FROM public.invariant_summary HAVING COUNT(*) = 6;
    ROLLBACK;
    SELECT COUNT(*) INTO total_restored FROM public.invariant_details;
    SELECT SUM(violation_count) INTO summary_restored FROM public.invariant_summary HAVING COUNT(*) = 6;
    IF rule = 'CHECK' THEN
        passed := total_injected = 0 AND summary_injected IS NOT DISTINCT FROM 0::bigint AND COALESCE(
            state = '23514' AND constraint_name = 'chk_customers_age_nonnegative', false
        );
    ELSE
        passed := total_injected = 1 AND found_expected
                  AND summary_injected IS NOT DISTINCT FROM 1::bigint AND summary_expected;
    END IF;
    passed := passed AND total_restored = 0 AND summary_restored IS NOT DISTINCT FROM 0::bigint;
    outcome := jsonb_build_object(
        'rule_id', rule, 'intervention', intervention, 'object_id', target_id,
        'before_violations', total_before, 'injected_violations', total_injected,
        'after_rollback_violations', total_restored, 'SQLSTATE', state, 'constraint_name', constraint_name,
        'summary_before_violations', summary_before, 'summary_injected_violations', summary_injected,
        'summary_after_rollback_violations', summary_restored,
        'result', CASE WHEN passed THEN 'PASS' ELSE 'FAIL' END
    );
    IF assert_pass AND passed IS NOT TRUE THEN
        RAISE EXCEPTION 'Контроль % не пройден', rule USING DETAIL = outcome::text;
    END IF;
END;
$fault$;
