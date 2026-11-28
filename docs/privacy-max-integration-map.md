# Privacy 1.0B.2A — карта проверок и следующих этапов

В 1.0B.2A добавлены выключенные проверки рекламы и офлайн-конверсий. Продуктовые проверки остаются планом. Техническая классификация приведена в [аудите исходящих сообщений](privacy-marketing-audit.md). Не заменять ими оплату, entitlement, владение, provider recovery, доставку и политику private media.

| Стадия | Текущая точка | Будущий порядок |
| --- | --- | --- |
| Начало новой обработки | `handlers.py` → `begin_poster`, `start_mode_photo`, `start_card_song_review`, `custom_start_form` | Определить категорию и разрешённый внутренний scope перед запросом материалов или личного текста |
| Приём фотографии | `handlers.py` → `collect_photo`, `collect_photosession_photo`, `collect_cartoon_photo`, `collect_animation_photo`; `private_media.py` → `retain_photo_payload` и `retain_image_url` | Проверить точный scope и владельца до скачивания, сохранения или выдачи внешней ссылки |
| Фото и сведения детей | `ded_moroz.py` → `collect`; `ded_moroz_family.py` → `collect_input`, `queue_audio`; `handlers.py` → `ded_moroz_family_action`, `collect_birthday_number` | Определить, какие сведения собираются и кто заявил полномочия. Требования утвердить отдельно для детского и смешанного материала |
| Оферта и новый платный заказ | `handlers.py` → `buy`, `buy_callback`, `send_photo_trial_checkout`, `photo_template_checkout`, `music_upfront_checkout`, `send_cartoon_checkout`, `prepare_audio_checkout`, `checkout_song_product`; `ded_moroz_sales.py` → `checkout` | Предъявить применимую версию перед созданием нового обязательства. Существующие платежи, состояние ledger и webhook сохраняют собственные проверки |
| Бесплатная генерация | `handlers.py` → `generate_and_send`, `run_family_photosession`, `collect_card_text`, `collect_sphere`, `animation_free_1111` | Проверить новый scope перед обработкой и началом работ. Отказ не должен списывать кредит и не изменяет промо |
| Повторная генерация | `handlers.py` → `audio_regenerate`, `retry_current_photosession`, `resume_cartoon_photo`; `ded_moroz.py` → `regenerate` | Различить повторный показ результата, перезапуск уже начатой работы и новый внешний submit. Каждый новый submit требует свежего решения |
| POST поставщику | `image_service.py` → `_generate_image_bytes`; `audio_service.py` → `generate_song`; `video_service.py` → `create_video_task`; `ded_moroz.py` → `Worker.process`; `multstudio/worker.py` → `Worker.execute` | Проверить владение, scope и media policy до отправки. Зафиксировать durable claim перед новым POST. Не держать SQLite-транзакцию во время сети |
| Фоновая обработка и recovery | `photo_orders.py` → `PaidPhotoWorker.process`; `audio_orders.py` → `PaidAudioWorker.process`; `musical_orders.py` → `PaidMusicalWorker.process`; `cartoon_orders.py` → `PaidCartoonWorker.process`; `animation_orders.py` → `PaidAnimationWorker.process`; `payment_recovery.py` → `claim_photo_recovery`; `handlers.py` → `resume_paid_photo` | Разделить сохранённый результат, polling существующей задачи и неизвестный POST. Автоматический повтор POST недопустим без подтверждения исхода или поддержки идемпотентности поставщиком |
| Доставка | `photo_orders.py` → `deliver_photo_result`; `handlers.py` → `deliver_paid_photo`, `send_song_result`; `video_delivery.py` → `send_video_share` | Сохранить проверки получателя и владельца. Доступ к уже оплаченному результату регулируется собственным основанием |
| Реклама | `promo_service.py` → `send_repeat_offer`; `handlers.py` → `broadcast`, `segmented_broadcast`, `broadcast_1111`; `black_friday_broadcast.py`, `mother_broadcast.py`, `ded_moroz_broadcast.py`, `ded_moroz_family_broadcast.py` → `send` | После классификации сообщения проверять актуальный marketing consent перед отправкой. Транзакционные сообщения идут отдельным путём |
| Офлайн-конверсии | `metrika_service.py` → `send_offline_conversion`; вызовы из `handlers.py` → `generate_and_send`, `run_family_photosession`, `generate_cartoon_avatar_choice` | Перед записью и отправкой отдельно проверять серверную цель аналитики, минимизировать поля и срок хранения |

## Последовательность B.2

1. Утвердить цели, документы и scope, включая детей, группу и версионность оферты. Проверить режим отказа и основания для уже оплаченных работ.
2. Проверить в выделенном MAX sandbox формат recipient для callback и представление длинного текста, затем подтвердить стабильность временного scope и переход к авторитетному ID материала.
3. Отдельно ввести проверки отправки рекламы и аналитики. Проверить, что транзакционная доставка и оплата не зависят от рекламного выбора.
4. Перед работой с очередями отрепетировать гонки отзыва и durable claim, recovery уже начатых задач и сверку после восстановления реестра. Между локальной отметкой dispatch и фактическим HTTP сохраняется окно гонки.
5. Вводить product gates по согласованному плану, начиная со сбора данных. Назначить операторов пилота, мониторинг отказов и процедуру остановки. Состояние ранее заблокированных private media продуктов остаётся предметом отдельного review.

Источники базы — технический аудит в PR №263 и исходники Security 1.1.3 из PR №266. Схема проектируемой передачи описана в [плане интеграции ядра](privacy-consent-integration-plan.md).
