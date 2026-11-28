-- Идентификаторы нарушивших правило объектов и значения для диагностики.
SELECT invariant_id, object_id, reason, expected_or_reference, actual_value
FROM public.invariant_details
ORDER BY invariant_id, object_id;
