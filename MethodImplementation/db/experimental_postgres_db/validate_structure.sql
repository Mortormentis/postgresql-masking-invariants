-- Independent diagnostic report for structural and simple data-format checks.
-- The actual PK/FK/UNIQUE/NOT NULL/CHECK constraints are defined in schema.sql.
-- These SELECTs independently verify that the loaded rows satisfy those rules.

WITH checks AS (
    SELECT 'S01'::text AS check_id, 'Orphan accounts.customer_id'::text AS description,
           COUNT(*)::bigint AS violations
    FROM public.accounts a LEFT JOIN public.customers c ON c.id = a.customer_id
    WHERE c.id IS NULL
    UNION ALL
    SELECT 'S02', 'Orphan orders.customer_id', COUNT(*)::bigint
    FROM public.orders o LEFT JOIN public.customers c ON c.id = o.customer_id
    WHERE c.id IS NULL
    UNION ALL
    SELECT 'S03', 'Orphan payments.order_id', COUNT(*)::bigint
    FROM public.payments p LEFT JOIN public.orders o ON o.id = p.order_id
    WHERE o.id IS NULL
    UNION ALL
    SELECT 'S04', 'Orphan transactions.account_id', COUNT(*)::bigint
    FROM public.transactions t LEFT JOIN public.accounts a ON a.id = t.account_id
    WHERE a.id IS NULL
    UNION ALL
    SELECT 'S05', 'Rows with duplicate customer email',
           COALESCE(SUM(duplicate_rows), 0)::bigint
    FROM (
        SELECT COUNT(*) - 1 AS duplicate_rows
        FROM public.customers
        GROUP BY email
        HAVING COUNT(*) > 1
    ) d
    UNION ALL
    SELECT 'S06', 'NULL mandatory customer fields', COUNT(*)::bigint
    FROM public.customers
    WHERE id IS NULL OR full_name IS NULL OR email IS NULL OR phone IS NULL
       OR birth_date IS NULL OR age_years IS NULL
    UNION ALL
    SELECT 'S07', 'NULL mandatory account fields', COUNT(*)::bigint
    FROM public.accounts
    WHERE id IS NULL OR customer_id IS NULL OR opened_at IS NULL
       OR initial_balance IS NULL OR balance IS NULL
    UNION ALL
    SELECT 'S08', 'NULL mandatory order fields', COUNT(*)::bigint
    FROM public.orders
    WHERE id IS NULL OR customer_id IS NULL OR opened_at IS NULL
       OR status IS NULL OR total IS NULL
    UNION ALL
    SELECT 'S09', 'NULL mandatory payment fields', COUNT(*)::bigint
    FROM public.payments
    WHERE id IS NULL OR order_id IS NULL OR amount IS NULL OR status IS NULL
    UNION ALL
    SELECT 'S10', 'NULL mandatory transaction fields', COUNT(*)::bigint
    FROM public.transactions
    WHERE id IS NULL OR account_id IS NULL OR occurred_at IS NULL
       OR amount IS NULL OR status IS NULL
    UNION ALL
    SELECT 'S11', 'Negative initial account balance', COUNT(*)::bigint
    FROM public.accounts
    WHERE initial_balance < 0
    UNION ALL
    SELECT 'S12', 'Negative order total or invalid order status', COUNT(*)::bigint
    FROM public.orders
    WHERE total < 0 OR status NOT IN ('open', 'closed', 'paid_closed', 'cancelled')
    UNION ALL
    SELECT 'S13', 'Negative payment amount or invalid payment status', COUNT(*)::bigint
    FROM public.payments
    WHERE amount < 0 OR status NOT IN ('pending', 'posted', 'cancelled')
    UNION ALL
    SELECT 'S14', 'Invalid transaction status', COUNT(*)::bigint
    FROM public.transactions
    WHERE status NOT IN ('pending', 'posted', 'cancelled')
    UNION ALL
    SELECT 'S15', 'Negative customer age', COUNT(*)::bigint
    FROM public.customers
    WHERE age_years < 0
    UNION ALL
    SELECT 'S16', 'Email does not have a simple valid display format', COUNT(*)::bigint
    FROM public.customers
    WHERE email !~ '^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$'
    UNION ALL
    SELECT 'S17', 'Phone has unsupported characters or 7-15 digits condition fails', COUNT(*)::bigint
    FROM public.customers
    WHERE phone !~ '^[+0-9 ().-]+$'
       OR length(regexp_replace(phone, '[^0-9]', '', 'g')) NOT BETWEEN 7 AND 15
)
SELECT check_id, description, violations,
       CASE WHEN violations = 0 THEN 'PASS' ELSE 'FAIL' END AS result
FROM checks
ORDER BY check_id;
