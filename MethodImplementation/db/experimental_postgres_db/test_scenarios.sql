-- Ожидания передаются из metadata.json для выбранного масштаба через psql -v.
\set ON_ERROR_STOP on
\set AUTOCOMMIT on

SELECT :{?fixture_order_id} AND :{?fixture_payment_ids} AND :{?fixture_mixed_account_id}
       AND :{?fixture_operation_ids} AND :{?fixture_empty_account_id} AS fixture_present
\gset
\if :fixture_present
\else
DO $missing$
BEGIN
    RAISE EXCEPTION 'Передайте ожидания эталона через пять переменных fixture_* из metadata.json.';
END;
$missing$;
\endif

\ir scenario_queries.sql

CREATE FUNCTION pg_temp.assert_scenario(passed boolean, scenario text) RETURNS text
LANGUAGE plpgsql AS $assert$
BEGIN
    IF passed IS NOT TRUE THEN
        RAISE EXCEPTION 'Сценарий % не подтвердил ожидаемый результат.', scenario;
    END IF;
    RETURN scenario || ' PASS';
END;
$assert$;

SELECT pg_temp.assert_scenario((
    SELECT t.object_id = :'fixture_order_id'::bigint
           AND t.posted_ids = :'fixture_payment_ids'::bigint[] AND t.posted_count > 0
           AND t.posted_count = CARDINALITY(:'fixture_payment_ids'::bigint[])
    FROM pg_temp.scenario_t1(:'fixture_order_id'::bigint) t
), 'T1') AS result;

SELECT pg_temp.assert_scenario((
    SELECT t.object_id = :'fixture_mixed_account_id'::bigint
           AND t.posted_ids = :'fixture_operation_ids'::bigint[] AND t.posted_count > 0
           AND t.posted_count = CARDINALITY(:'fixture_operation_ids'::bigint[])
    FROM pg_temp.scenario_t2(:'fixture_mixed_account_id'::bigint) t
), 'T2 (смешанные статусы)') AS result;

SELECT pg_temp.assert_scenario((
    SELECT t.object_id = :'fixture_empty_account_id'::bigint
           AND t.posted_ids = '{}'::bigint[] AND t.posted_count = 0
    FROM pg_temp.scenario_t2(:'fixture_empty_account_id'::bigint) t
), 'T2 (пустая выписка)') AS result;

-- CALL должен оставаться отдельной командой, чтобы процедура выполнила ROLLBACK.
CALL pg_temp.scenario_t3(:'fixture_mixed_account_id'::bigint, NULL)
\gset t3_
SELECT pg_temp.assert_scenario((:'t3_outcome'::jsonb ->> 'passed')::boolean, 'T3') AS result;
SELECT :'t3_outcome'::jsonb AS outcome;
