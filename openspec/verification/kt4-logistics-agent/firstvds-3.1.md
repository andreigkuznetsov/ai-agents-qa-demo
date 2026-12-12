# Приёмка 3.1 на FirstVDS

Изменение `kt4-logistics-agent`, [Issue №25](https://github.com/andreigkuznetsov/ai-agents-qa-demo/issues/25), инфраструктурный срез PR 3. Испытанный Git SHA — `1449692012de9e823f1860e1688f38b2575c1715`. Владелец проекта сообщил результаты и принял инфраструктурные проверки 3.1 в сессии Codex 12.12.2026. Запись основана на переданных результатах. Исходные журналы остаются на VDS, их независимая сверка в этой сессии не выполнялась.

Command: На подготовленном FirstVDS выполнить `firstvds.sh` с действиями `preflight`, `prepare`, `build`, `start`, затем `flock.sh` и `recreate.sh` из проверочного пакета точного SHA.

Result: PASS

Evidence: Подтверждены ext4 bind mount, два процесса с Linux flock, пять отказов до доверенной подготовки и транспорта, пересоздание оператора с сохранением SQLite и ноль новых HTTP и POST при повторной доставке двух операций.

## Воспроизведение

Используется `kt4-31-firstvds-1449692012de.tar.gz` с SHA-256 `b0e82301215839f201a4d4b009e24ff5926a20b4841e58ccfa847fe36a99102d`. Для checkout служит `kt4-31-release-1449692012de.bundle` с SHA-256 `f1675ffa39adc7cb7e6e49ec08b3f42f8cc3288956250836a7fb5b969ef74644`. Подготовка, сверка сумм и разбор коллизии прежнего контейнера описаны в README архива. Процедура испытания предполагает подготовленный checkout, согласованный приватный bind mount и отсутствие конфликтующего оператора. Если есть прежний контейнер, требуется отдельное решение о его точном ID.

```bash
package_dir=/etc/ai-agents-qa-demo/kt4-31-1449692012de
run31() {
  sudo env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin \
    /bin/bash "$package_dir/firstvds.sh" "$@"
}
run31 preflight
run31 prepare
run31 build
run31 start
sudo env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin /bin/bash "$package_dir/flock.sh"
sudo env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin /bin/bash "$package_dir/recreate.sh"
```

## Переданные результаты

- Ubuntu 24.04, KVM, локальная ext4 на томе `vda3`. Docker Engine 29.10.1, Compose 5.8.0. Постоянный каталог доступен контейнеру через приватный bind mount, UID/GID `10001:10001`, каталог `0700`, файлы `0600`.
- Compose SHA-256 `1800e532787227e7a1d7958f1f78703e475ac93fdb8c87dc596fbc3dd8771742`. Image ID `sha256:a302d8dc6051a4288005c04d02fc829f159659570bf2a0f96a50628998ec857e`. Оператор работал в `network=none`, `published_ports=0`.
- `flock.sh` подтвердил SQLite `DELETE/EXTRA` и rollback. Три теста прошли за 32,12 с. Получены `PASS flock=busy,normal_release,kill_release replay_post=0` и `PASS private_report=exclusive_utf8_lf`.
- Проверки `mode`, `directory_symlink`, `file_symlink`, `hardlink` и `tmpfs` дали `BLOCKED_PRECONDITION`, `preparation=0`, `http=0` каждая.
- При пересоздании container ID изменился с `df12ecbbbe5b0f35f00bb86cbb049a371991796d1f141c4eb98388940f427535` на `f482e4e5851381a739b33ffb531ad7939eed1cbdb9d6d29bf80e3f9dbeb6045d`. Получены `same_sqlite_and_lock_inodes=true` и `sqlite_unchanged=true`.

| Фаза | Синтетический `operation_id` | POST до остановки | Состояние и счётчики при повторной доставке |
| --- | --- | --- | --- |
| `before` | `65065e23-fe10-4a2c-be3c-99957f91f60f` | `SEED before post=0` | Допуск израсходован, `UNKNOWN`, `new_http=0`, `new_post=0` |
| `after` | `8ed81200-e230-420c-838d-9acb178f75b6` | `SEED after post=1` | Допуск израсходован, `UNKNOWN`, `new_http=0`, `new_post=0` |

Исходные журналы идентифицируются по именам `flock.n3cSvdGY.log` и `recreation.g7NOeq35.log` в каталоге evidence испытанного SHA. В Git включена очищенная сводка без абсолютного пути хранилища, содержимого SQLite, ключей и credentials.

## Трассировка задачи 3.1

| AC и сценарий | Что подтверждает этот прогон |
| --- | --- |
| `AC-LAG-005 / SC-LAG-010` | Остановка после долговечного расходования допуска и до POST. После пересоздания тот же `operation_id` читается из прежнего SQLite, итог `UNKNOWN`, новых POST нет. Вариант ошибки фиксации в этот прогон не входит. |
| `AC-LAG-005 / SC-LAG-011` | Один POST принят контролируемым транспортом до остановки. При повторной доставке с тем же допуском новых HTTP и POST нет, итог `UNKNOWN`. Отдельная проверка двух процессов подтвердила занятость и освобождение lock после штатного и аварийного завершения. Подсчёт case в PostgreSQL в этом прогоне не выполнялся. |
| `AC-LAG-011 / SC-LAG-021` | Пять небезопасных профилей хранилища остановлены до доверенной подготовки и транспорта. Проверялся инфраструктурный preflight с синтетическим допуском. |
| `AC-LAG-011 / SC-LAG-022` | Инфраструктурная предпосылка доверенной подготовки. Оператор работает изолированно с приватным постоянным bind mount и отключённой сетью. Две синтетические операции проверены через контролируемый транспорт в этом контуре. |

PASS относится к проверкам хранилища, изоляции и восстановления задачи 3.1. DEC-08, провайдер, модель, бюджеты, выдача контекста live-попытки и live S01 остаются открытыми.
