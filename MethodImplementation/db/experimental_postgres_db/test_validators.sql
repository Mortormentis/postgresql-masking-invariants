-- Самопроверка производственных предикатов и активного CHECK на чистой копии.
\set ON_ERROR_STOP on
\ir invariant_objects.sql
\ir fault_controls.sql

SELECT format('CALL pg_temp.fault_control(%L, NULL, true)', id)
FROM (VALUES ('I1'), ('I2'), ('I3'), ('I4'), ('I5'), ('I6'), ('CHECK')) AS rules(id)
\gexec
