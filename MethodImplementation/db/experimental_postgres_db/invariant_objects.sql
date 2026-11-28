-- Независимые предикаты I1–I6. Одна строка на применимый объект правила.
CREATE OR REPLACE VIEW public.invariant_objects AS
WITH posted_payments AS (
    SELECT order_id, SUM(amount) AS amount
    FROM public.payments WHERE status = 'posted' GROUP BY order_id
), posted_operations AS (
    SELECT account_id, SUM(amount) AS amount
    FROM public.transactions WHERE status = 'posted' GROUP BY account_id
), customer_ages AS (
    SELECT id, age_years, EXTRACT(YEAR FROM AGE(DATE '2026-01-01', birth_date))::integer AS expected_age
    FROM public.customers
)
SELECT 'I1'::text AS invariant_id, id AS object_id, closed_at < opened_at AS violation,
       'Дата закрытия раньше даты открытия'::text AS reason,
       opened_at::text AS expected_or_reference, closed_at::text AS actual_value,
       closed_at = opened_at AS at_boundary
FROM public.orders
WHERE status IN ('closed', 'paid_closed') AND closed_at IS NOT NULL

UNION ALL
SELECT 'I2', o.id, o.total <> COALESCE(p.amount, 0::numeric),
       'Итог заказа отличается от суммы проведённых платежей',
       COALESCE(p.amount, 0::numeric)::text, o.total::text, NULL::boolean
FROM public.orders o LEFT JOIN posted_payments p ON p.order_id = o.id
WHERE o.status = 'paid_closed'

UNION ALL
SELECT 'I3', id, closed_at IS NULL, 'У завершённого заказа отсутствует дата закрытия',
       'Заполненная дата', closed_at::text, NULL::boolean
FROM public.orders WHERE status IN ('closed', 'paid_closed')

UNION ALL
SELECT 'I4', t.id, t.occurred_at < (a.opened_at::timestamp AT TIME ZONE 'UTC'),
       'Проведённая операция раньше открытия счёта (00:00 UTC)',
       (a.opened_at::timestamp AT TIME ZONE 'UTC')::text, t.occurred_at::text,
       t.occurred_at = (a.opened_at::timestamp AT TIME ZONE 'UTC')
FROM public.transactions t JOIN public.accounts a ON a.id = t.account_id
WHERE t.status = 'posted'

UNION ALL
SELECT 'I5', id, age_years <> expected_age,
       'Возраст не соответствует дате рождения на 2026-01-01',
       expected_age::text, age_years::text, NULL::boolean
FROM customer_ages

UNION ALL
SELECT 'I6', a.id, a.balance <> a.initial_balance + COALESCE(p.amount, 0::numeric),
       'Баланс отличается от начального остатка с учётом проведённых операций',
       (a.initial_balance + COALESCE(p.amount, 0::numeric))::text, a.balance::text, NULL::boolean
FROM public.accounts a LEFT JOIN posted_operations p ON p.account_id = a.id;

-- Производственные результаты, доступные также контрольным транзакциям.
CREATE OR REPLACE VIEW public.invariant_summary AS
WITH rules(invariant_id, description) AS (
    VALUES ('I1', 'Порядок дат завершённого заказа'),
           ('I2', 'Итог заказа и проведённые платежи'),
           ('I3', 'Дата закрытия завершённого заказа'),
           ('I4', 'Время проведённой операции относительно открытия счёта'),
           ('I5', 'Возраст на 2026-01-01'),
           ('I6', 'Баланс и проведённые операции')
), totals AS (
    SELECT r.invariant_id, r.description, COUNT(o.object_id) AS applicable_count,
           COUNT(*) FILTER (WHERE o.violation) AS violation_count
    FROM rules r LEFT JOIN public.invariant_objects o USING (invariant_id)
    GROUP BY r.invariant_id, r.description
)
SELECT invariant_id, description, applicable_count, violation_count,
       ROUND(100.0 * violation_count / NULLIF(applicable_count, 0), 4) AS violation_percent,
       CASE WHEN applicable_count = 0 THEN 'N/A'
            WHEN violation_count = 0 THEN 'PASS'
            ELSE 'FAIL' END AS result
FROM totals;

CREATE OR REPLACE VIEW public.invariant_details AS
SELECT invariant_id, object_id, reason, expected_or_reference, actual_value
FROM public.invariant_objects WHERE violation;
