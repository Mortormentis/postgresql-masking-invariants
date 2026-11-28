-- Verify that the expected PostgreSQL constraints and NOT NULL columns exist.
-- This checks the schema definition itself, not the data stored in the tables.

WITH expected_constraints(table_name, constraint_name, constraint_type) AS (
    VALUES
        ('customers', 'customers_pkey', 'p'),
        ('accounts', 'accounts_pkey', 'p'),
        ('orders', 'orders_pkey', 'p'),
        ('payments', 'payments_pkey', 'p'),
        ('transactions', 'transactions_pkey', 'p'),
        ('accounts', 'fk_accounts_customer', 'f'),
        ('orders', 'fk_orders_customer', 'f'),
        ('payments', 'fk_payments_order', 'f'),
        ('transactions', 'fk_transactions_account', 'f'),
        ('customers', 'uq_customers_email', 'u'),
        ('customers', 'chk_customers_age_nonnegative', 'c'),
        ('accounts', 'chk_accounts_initial_balance_nonnegative', 'c'),
        ('orders', 'chk_orders_total_nonnegative', 'c'),
        ('orders', 'chk_orders_status', 'c'),
        ('payments', 'chk_payments_amount_nonnegative', 'c'),
        ('payments', 'chk_payments_status', 'c'),
        ('transactions', 'chk_transactions_status', 'c')
), expected_not_null(table_name, column_name) AS (
    VALUES
        ('customers', 'id'), ('customers', 'full_name'), ('customers', 'email'),
        ('customers', 'phone'), ('customers', 'birth_date'), ('customers', 'age_years'),
        ('accounts', 'id'), ('accounts', 'customer_id'), ('accounts', 'opened_at'),
        ('accounts', 'initial_balance'), ('accounts', 'balance'),
        ('orders', 'id'), ('orders', 'customer_id'), ('orders', 'opened_at'),
        ('orders', 'status'), ('orders', 'total'),
        ('payments', 'id'), ('payments', 'order_id'), ('payments', 'amount'), ('payments', 'status'),
        ('transactions', 'id'), ('transactions', 'account_id'), ('transactions', 'occurred_at'),
        ('transactions', 'amount'), ('transactions', 'status')
), expected_nullable(table_name, column_name) AS (
    VALUES
        ('orders', 'closed_at')
), expected_types(table_name, column_name, data_type, char_length, numeric_precision, numeric_scale) AS (
    VALUES
        ('customers', 'id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('customers', 'full_name', 'character varying', 200, NULL::integer, NULL::integer),
        ('customers', 'email', 'character varying', 255, NULL::integer, NULL::integer),
        ('customers', 'phone', 'character varying', 30, NULL::integer, NULL::integer),
        ('customers', 'birth_date', 'date', NULL::integer, NULL::integer, NULL::integer),
        ('customers', 'age_years', 'integer', NULL::integer, NULL::integer, NULL::integer),
        ('accounts', 'id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('accounts', 'customer_id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('accounts', 'opened_at', 'date', NULL::integer, NULL::integer, NULL::integer),
        ('accounts', 'initial_balance', 'numeric', NULL::integer, 14, 2),
        ('accounts', 'balance', 'numeric', NULL::integer, 14, 2),
        ('orders', 'id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('orders', 'customer_id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('orders', 'opened_at', 'date', NULL::integer, NULL::integer, NULL::integer),
        ('orders', 'closed_at', 'date', NULL::integer, NULL::integer, NULL::integer),
        ('orders', 'status', 'character varying', 30, NULL::integer, NULL::integer),
        ('orders', 'total', 'numeric', NULL::integer, 14, 2),
        ('payments', 'id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('payments', 'order_id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('payments', 'amount', 'numeric', NULL::integer, 14, 2),
        ('payments', 'status', 'character varying', 30, NULL::integer, NULL::integer),
        ('transactions', 'id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('transactions', 'account_id', 'bigint', NULL::integer, NULL::integer, NULL::integer),
        ('transactions', 'occurred_at', 'timestamp with time zone', NULL::integer, NULL::integer, NULL::integer),
        ('transactions', 'amount', 'numeric', NULL::integer, 14, 2),
        ('transactions', 'status', 'character varying', 30, NULL::integer, NULL::integer)
), checks AS (
    SELECT
        'CONSTRAINT'::text AS check_type,
        e.table_name || '.' || e.constraint_name AS checked_object,
        CASE WHEN c.oid IS NULL OR NOT c.convalidated OR EXISTS (
            SELECT 1 FROM pg_trigger t
            WHERE t.tgconstraint = c.oid AND t.tgenabled NOT IN ('O', 'A')
        ) THEN 'FAIL' ELSE 'PASS' END::text AS result,
        CASE WHEN c.oid IS NULL THEN 'Ожидаемое ограничение отсутствует'
             WHEN NOT c.convalidated THEN 'Ограничение создано без проверки существующих строк'
             WHEN EXISTS (
                 SELECT 1 FROM pg_trigger t
                 WHERE t.tgconstraint = c.oid AND t.tgenabled NOT IN ('O', 'A')
             ) THEN 'Триггер ограничения выключен для обычной сессии'
             ELSE 'Ограничение активно' END::text AS details
    FROM expected_constraints e
    LEFT JOIN pg_constraint c
           ON c.conname::text = e.constraint_name
          AND c.conrelid = to_regclass('public.' || e.table_name)
          AND c.contype::text = e.constraint_type

    UNION ALL

    SELECT
        'NOT NULL',
        e.table_name || '.' || e.column_name,
        CASE WHEN c.column_name IS NOT NULL AND c.is_nullable = 'NO' THEN 'PASS' ELSE 'FAIL' END,
        CASE
            WHEN c.column_name IS NULL THEN 'Expected column is missing'
            WHEN c.is_nullable = 'YES' THEN 'Column is nullable but must be NOT NULL'
            ELSE 'Column is NOT NULL'
        END
    FROM expected_not_null e
    LEFT JOIN information_schema.columns c
           ON c.table_schema = 'public'
          AND c.table_name = e.table_name
          AND c.column_name = e.column_name

    UNION ALL

    SELECT
        'NULLABLE',
        e.table_name || '.' || e.column_name,
        CASE WHEN c.column_name IS NOT NULL AND c.is_nullable = 'YES' THEN 'PASS' ELSE 'FAIL' END,
        CASE
            WHEN c.column_name IS NULL THEN 'Expected column is missing'
            WHEN c.is_nullable = 'NO' THEN 'Column must allow NULL'
            ELSE 'Column allows NULL as required'
        END
    FROM expected_nullable e
    LEFT JOIN information_schema.columns c
           ON c.table_schema = 'public'
          AND c.table_name = e.table_name
          AND c.column_name = e.column_name

    UNION ALL

    SELECT
        'DATA TYPE',
        e.table_name || '.' || e.column_name,
        CASE
            WHEN c.column_name IS NOT NULL
             AND c.data_type = e.data_type
             AND (e.char_length IS NULL OR c.character_maximum_length = e.char_length)
             AND (e.numeric_precision IS NULL OR c.numeric_precision = e.numeric_precision)
             AND (e.numeric_scale IS NULL OR c.numeric_scale = e.numeric_scale)
            THEN 'PASS' ELSE 'FAIL'
        END,
        CASE
            WHEN c.column_name IS NULL THEN 'Expected column is missing'
            WHEN c.data_type <> e.data_type THEN 'Expected ' || e.data_type || ', found ' || c.data_type
            WHEN e.char_length IS NOT NULL AND c.character_maximum_length <> e.char_length THEN 'Unexpected character length'
            WHEN e.numeric_precision IS NOT NULL AND c.numeric_precision <> e.numeric_precision THEN 'Unexpected NUMERIC precision'
            WHEN e.numeric_scale IS NOT NULL AND c.numeric_scale <> e.numeric_scale THEN 'Unexpected NUMERIC scale'
            ELSE 'Data type and precision match the specification'
        END
    FROM expected_types e
    LEFT JOIN information_schema.columns c
           ON c.table_schema = 'public'
          AND c.table_name = e.table_name
          AND c.column_name = e.column_name
)
SELECT check_type, checked_object, result, details
FROM checks
ORDER BY check_type, checked_object;
