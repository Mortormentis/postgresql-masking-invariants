\set ON_ERROR_STOP on
-- Run with psql from the project root directory.
BEGIN;
TRUNCATE TABLE public.transactions, public.payments, public.orders, public.accounts, public.customers RESTART IDENTITY;
\copy public.customers (id, full_name, email, phone, birth_date, age_years) FROM 'data/100000/customers.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
\copy public.accounts (id, customer_id, opened_at, initial_balance, balance) FROM 'data/100000/accounts.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
\copy public.orders (id, customer_id, opened_at, closed_at, status, total) FROM 'data/100000/orders.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
\copy public.payments (id, order_id, amount, status) FROM 'data/100000/payments.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
\copy public.transactions (id, account_id, occurred_at, amount, status) FROM 'data/100000/transactions.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
SELECT setval(pg_get_serial_sequence('public.customers', 'id'), COALESCE((SELECT MAX(id) FROM public.customers), 1), EXISTS (SELECT 1 FROM public.customers));
SELECT setval(pg_get_serial_sequence('public.accounts', 'id'), COALESCE((SELECT MAX(id) FROM public.accounts), 1), EXISTS (SELECT 1 FROM public.accounts));
SELECT setval(pg_get_serial_sequence('public.orders', 'id'), COALESCE((SELECT MAX(id) FROM public.orders), 1), EXISTS (SELECT 1 FROM public.orders));
SELECT setval(pg_get_serial_sequence('public.payments', 'id'), COALESCE((SELECT MAX(id) FROM public.payments), 1), EXISTS (SELECT 1 FROM public.payments));
SELECT setval(pg_get_serial_sequence('public.transactions', 'id'), COALESCE((SELECT MAX(id) FROM public.transactions), 1), EXISTS (SELECT 1 FROM public.transactions));
COMMIT;
\echo 'CSV data loaded successfully.'
