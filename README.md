# postgresql-masking-invariants
Experimental evaluation of business invariant preservation during static data masking in PostgreSQL relational databases.

Стенд сравнивает четыре реализации статического маскирования PostgreSQL по сохранению бизнес-инвариантов и пригодности данных для прикладных сценариев. В комплект входят синтетические наборы на 1 000, 10 000 и 100 000 заказов, дампы, SQL-валидаторы и архивы измерений.

[Установка, запуск и разбор результатов](MethodImplementation/README.md)

## Архивы экспериментов

- Пилоты на 1 000 заказов. [Проверка запуска из корня репозитория](MethodImplementation/results/pilot-relocation-20261125-130911/metadata.json) · [T4 и интервалы](MethodImplementation/results/pilot-utility-20261127/metadata.json)
- Полное сравнение S1, S2, S3 и S2R. [Уточнённый протокол](MethodImplementation/results/full-s2r-reviewed/metadata.json) · [Диагностика границ и денежных отклонений](MethodImplementation/results/full-s2r-diagnostics-20261125-122026/metadata.json) · [T4 и интервалы](MethodImplementation/results/full-utility-20261127/metadata.json)
- [Анализ чувствительности](MethodImplementation/results/sensitivity-utility-20261127/metadata.json)
- [Парный контроль общих и независимых сдвигов](MethodImplementation/results/shift-control-diagnostics/metadata.json)

Стенд перенесён из исходного коммита `59cc9cde4cebc52b73584173ef67e9a562465088`. Исторический `SHA256SUMS.txt` содержит строку для локального `.gitignore` исходного каталога. Команда для PowerShell из корня репозитория проверяет все поставляемые файлы из списка.

```powershell
$maskFixtureDir = 'MethodImplementation/db/experimental_postgres_db'
Get-Content -LiteralPath (Join-Path $maskFixtureDir 'SHA256SUMS.txt') | ForEach-Object {
    $maskDigest, $maskFile = $_ -split '  ', 2
    if ($maskFile -ne '.gitignore') {
        $maskPath = Join-Path $maskFixtureDir $maskFile
        $maskActual = (Get-FileHash -Algorithm SHA256 -LiteralPath $maskPath -ErrorAction Stop).Hash
        if ($maskActual -ne $maskDigest) { throw "Контрольная сумма не совпала у $maskFile" }
    }
}
```
