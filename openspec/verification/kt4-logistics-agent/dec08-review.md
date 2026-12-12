# Ручная сверка дополнения DEC-08 с офлайн-адаптером

12.12.2026 · [Дополнение](../../../docs/development/kt4-dec08-cloudru.md) · задача 3.2 · [PR #29](https://github.com/andreigkuznetsov/ai-agents-qa-demo/pull/29)

Проверялся исторический коммит `99e3d64e03ac2502c68efc3758c9aef696b70ec8`.
Результаты ниже относятся только к перечисленным свойствам адаптера с тестовым транспортом.
CI документационного PR проверяет собственный SHA и манифест. Исполняемых ссылок на отсутствующий в main код нет.
Фактический API, биллинг, маршрут и live S01 здесь не проверялись.

## Воспроизведение

В чистом checkout PR #29 с установленными по lock-файлу зависимостями backend выполнить из корня
в PowerShell. Сверить SHA обоих источников, имя Backend CI и вывод success. В журнале для каждой
группы сверить имена, параметры и число PASSED с тестами по ссылкам ниже.

```powershell
git rev-parse HEAD
gh run view 49014473899 --json headSha,conclusion,name,url
gh run view 49014473899 --log | Select-String 'test_kt4_cloudru.py::test_(two_trusted_contexts|serialized_cloud_profile|executor_cloud_policy|six_cloud_calls_only|single_request_no_redirect_or_retry|deadline_includes_token_count).*PASSED'
```

Дополнительный локальный повтор в Windows на этом SHA дал 26 passed, 20 deselected.
В системном Temp 11 случаев с журналом завершились OPERATION_JOURNAL_UNAVAILABLE.
Для повтора использован новый каталог под домашним каталогом на NTFS с действующими проверками ACL.
Для pytest нужен уникальный несуществующий путь вне репозитория.

```powershell
Set-Location backend
$t = Join-Path $HOME "dec08-manual-$(New-Guid)"
.venv/Scripts/python.exe -B -m pytest -p no:cacheprovider -q tests/test_kt4_cloudru.py -k 'test_two_trusted_contexts or test_serialized_cloud_profile or test_executor_cloud_policy or test_six_cloud_calls_only or test_single_request_no_redirect_or_retry or test_deadline_includes_token_count' -v --basetemp=$t
```

## AC-LAG-002 / SC-LAG-003

Command: Сверить test_serialized_cloud_profile и test_two_trusted_contexts в выводе команд выше с границами доверия дополнения.

Result: PASS

Evidence: 2 PASSED в [Backend CI #49014473899](https://github.com/andreigkuznetsov/ai-agents-qa-demo/actions/runs/49014473899). Проверены [сериализованное тело и заголовки](https://github.com/andreigkuznetsov/ai-agents-qa-demo/blob/99e3d64e03ac2502c68efc3758c9aef696b70ec8/backend/tests/test_kt4_cloudru.py#L89) и [изоляция двух контекстов](https://github.com/andreigkuznetsov/ai-agents-qa-demo/blob/99e3d64e03ac2502c68efc3758c9aef696b70ec8/backend/tests/test_kt4_cloudru.py#L426). Синтетические секреты контекстов отсутствуют в теле, ключ модели передан в заголовке провайдера.

## AC-LAG-008 / SC-LAG-016

Command: Сверить все параметры test_executor_cloud_policy в том же журнале и условия допуска POST в тесте.

Result: PASS

Evidence: 10 PASSED в [том же запуске](https://github.com/andreigkuznetsov/ai-agents-qa-demo/actions/runs/49014473899). [Проверка политики](https://github.com/andreigkuznetsov/ai-agents-qa-demo/blob/99e3d64e03ac2502c68efc3758c9aef696b70ec8/backend/tests/test_kt4_cloudru.py#L314) допускает синтетический POST только в контрольном случае none. Девять недопустимых вариантов, включая пакет и лишние аргументы, отклонены.

## AC-LAG-009 / SC-LAG-017

Command: Сверить test_single_request_no_redirect_or_retry, test_deadline_includes_token_count и test_six_cloud_calls_only в том же журнале со счётчиками транспорта.

Result: PASS

Evidence: 14 PASSED в [том же запуске](https://github.com/andreigkuznetsov/ai-agents-qa-demo/actions/runs/49014473899). Проверены [одна отправка без повтора и перехода по redirect в 11 случаях](https://github.com/andreigkuznetsov/ai-agents-qa-demo/blob/99e3d64e03ac2502c68efc3758c9aef696b70ec8/backend/tests/test_kt4_cloudru.py#L164), [две границы дедлайна](https://github.com/andreigkuznetsov/ai-agents-qa-demo/blob/99e3d64e03ac2502c68efc3758c9aef696b70ec8/backend/tests/test_kt4_cloudru.py#L480) и [отказ до седьмого обращения к транспорту](https://github.com/andreigkuznetsov/ai-agents-qa-demo/blob/99e3d64e03ac2502c68efc3758c9aef696b70ec8/backend/tests/test_kt4_cloudru.py#L504). Проверка ограничена модельными вызовами.
