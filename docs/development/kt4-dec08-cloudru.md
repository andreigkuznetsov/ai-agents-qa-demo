# DEC-08. Офлайн-профиль Cloud.ru Foundation Models

12.12.2026 · `kt4-logistics-agent` · [Issue #25](https://github.com/andreigkuznetsov/ai-agents-qa-demo/issues/25) · задача 3.2

Это дополнение фиксирует согласованный офлайн-профиль и не заменяет нормативную базовую линию.
[Исходное решение DEC-08](kt4-business-decisions.md), история кандидатов и условия допуска live сохраняются.
Владелец принял офлайн-реализацию [адаптера на коммите `99e3d64e03ac2502c68efc3758c9aef696b70ec8`](https://github.com/andreigkuznetsov/ai-agents-qa-demo/blob/99e3d64e03ac2502c68efc3758c9aef696b70ec8/backend/app/logistics_agent_cloudru.py)
из [Draft PR #29](https://github.com/andreigkuznetsov/ai-agents-qa-demo/pull/29) как часть задачи 3.2.
Задача остаётся открытой. [Ручная сверка](../../openspec/verification/kt4-logistics-agent/dec08-review.md) ограничена синтетическими ответами.

## Согласованный профиль

| Свойство | Значение |
|---|---|
| Провайдер | Cloud.ru Foundation Models |
| Модель | `ai-sage/GigaChat3-10B-A1.8B` (Сбер), внутреннее размещение по [каталогу Cloud.ru](https://cloud.ru/docs/foundation-models/ug/topics/overview__available__models) |
| [Chat Completions](https://cloud.ru/docs/foundation-models/ug/topics/api-ref) | `POST https://foundation-models.api.cloud.ru/v1/chat/completions` |
| Клиент | HTTP-клиент проекта с явно заданной моделью, без перенаправлений и прокси окружения |
| Повторы и переключение | Автоматические retries и fallback запрещены. Резервный кандидат `openai/gpt-oss-120b` не разрешён к использованию |

## Границы доверия

Модель получает очищенный ModelInput и только разрешённую на шаге декларацию инструмента, если она нужна.
Ключ провайдера передаётся только в доверенном заголовке. Сервер проверяет число предложений, имя,
аргументы и допустимость действия. Пакет из нескольких вызовов отклоняется целиком.
Передача `strict` и `parallel_tool_calls` не доказывает соблюдения этих условий провайдером.

## Условия дальнейшей приёмки

До завершения 3.2 требуется проверить доступ с FirstVDS, фактический API-контракт, вызовы инструментов,
usage, фактическую модель и маршрут обработки. Несовпадение model ID требует отказа.
Совпадение ID само по себе не устанавливает маршрут. Возможность закрепить и проверить неизменяемую
ревизию весов не подтверждена. Обход географических ограничений запрещён.

Отдельного согласования требуют ключ и его использование, сетевые проверки, платная диагностика,
[тариф](https://cloud.ru/documents/tariffs/evolution/foundation-models) и [условия расчёта](https://cloud.ru/documents/contracts/terms-of-service/evolution/foundation-models/description-foundation-models),
лимиты времени, попыток и расходов, live S01 и смена профиля. Фактический контракт, тарифы и бюджеты live остаются открытыми.
