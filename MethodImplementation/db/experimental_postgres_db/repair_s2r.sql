-- I3. Заполняем пропущенную дату закрытия завершённых заказов.
UPDATE public.orders
SET closed_at = opened_at
WHERE status IN ('closed', 'paid_closed') AND closed_at IS NULL
RETURNING id;

-- I1. Восстанавливаем порядок дат завершённых заказов.
UPDATE public.orders
SET closed_at = opened_at
WHERE status IN ('closed', 'paid_closed') AND closed_at < opened_at
RETURNING id;

-- I4. Переносим ранние проведённые операции на момент открытия счёта.
UPDATE public.transactions t
SET occurred_at = a.opened_at::timestamp AT TIME ZONE 'UTC'
FROM public.accounts a
WHERE a.id = t.account_id AND t.status = 'posted'
  AND t.occurred_at < (a.opened_at::timestamp AT TIME ZONE 'UTC')
RETURNING t.id;

-- I5. Рассчитываем полные годы на фиксированную дату политики.
UPDATE public.customers
SET age_years = EXTRACT(YEAR FROM AGE(%s::date, birth_date))::integer
WHERE age_years IS DISTINCT FROM EXTRACT(YEAR FROM AGE(%s::date, birth_date))::integer
RETURNING id;

-- I2. Суммируем записанные проведённые платежи в точном типе NUMERIC.
WITH totals AS (
    SELECT o.id, COALESCE(SUM(p.amount), 0::numeric) AS total
    FROM public.orders o
    LEFT JOIN public.payments p ON p.order_id = o.id AND p.status = 'posted'
    WHERE o.status = 'paid_closed'
    GROUP BY o.id
)
UPDATE public.orders o SET total = t.total
FROM totals t WHERE t.id = o.id AND o.total IS DISTINCT FROM t.total
RETURNING o.id;

-- I6. Учитываем только записанные проведённые операции со знаком.
WITH balances AS (
    SELECT a.id, a.initial_balance + COALESCE(SUM(t.amount), 0::numeric) AS balance
    FROM public.accounts a
    LEFT JOIN public.transactions t ON t.account_id = a.id AND t.status = 'posted'
    GROUP BY a.id
)
UPDATE public.accounts a SET balance = b.balance
FROM balances b WHERE b.id = a.id AND a.balance IS DISTINCT FROM b.balance
RETURNING a.id;
