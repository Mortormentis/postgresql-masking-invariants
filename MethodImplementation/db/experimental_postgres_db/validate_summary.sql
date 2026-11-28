-- Сводка по каноническому набору применимых объектов.
SELECT invariant_id, description, applicable_count, violation_count, violation_percent, result
FROM public.invariant_summary
ORDER BY invariant_id;
