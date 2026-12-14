# Зміни: ранжування з урахуванням маржі

Що змінено (профіль `personalized`):

- `app/ranking/personalized.py`: підсумковий рейтинг **R = 0,6·S + 0,4·M** (S індекс придатності 0–100, M індекс вигідності:
  маржа з 1 га, нормована мін-макс за оціненими культурами). Ключ сортування = сівозміна → поріг придатності (за `mid`) →
  R (без маржі завжди після розрахованих) → `lo`/`mid`/id. Крайні випадки M описані в `docs/api-contract.md`.
  Оцінюється весь каталог; повертаються топ-`max_results` плюс обрані культури (`compare_crops`) зі справжнім місцем.
- Нові числа: `rating_index` (R, головне), `suitability_index` (S), `profit_index` (M); `rating_weights` у відповіді.
- Нові прапорці: `is_profitable` (null = невідомо), `missing_price`, `economics_issues`, `weather_applied`,
  `rotation_applied` (з реальних даних персоналізації), `saturated`, `is_selected`, `suitability_rank`, `margin_rank`.
- Результат: `rank_total`, `primary_ok`, `no_profitable_crop`, `economics_unknown`, `selected_not_ranked`.
- `no_profitable_crop` істинний, лише якщо маржу розраховано і жодна не > 0; відсутність економіки це `economics_unknown`.
- Ліміти 5 → 50 у всіх п'яти місцях (`Options`, `RankedCrop.rank`, `RecommendationResult.results`,
  `CropResponse.rank`, `RecommendationResponse.results`). Типове `max_results` лишилось 5.
- `PersonalizationPolicy.suitability_min` (0.3 на шкалі процентилів; у вихідній гілці 0.6 для старого бала) і `profit_weight` (0.4) у `rules/personalization.json`
  (входять у хеш політики; EXPERIMENTAL). Окремих налаштувань у `config.py` немає, щоб не було двох джерел значень.
- `app/rules/models.py`: `month_day` розбирає дату з роком 2000 (високосний), тож `02-29` валідна.
- `app/api/responses.py`: `score_lo/hi`, переклад кодів `ECON_*`, вердикт з урахуванням маржі.
- Тести: `tests/test_margin_ranking.py` (23 тести), оновлено `test_api.py` і `test_personalization.py`.
- Документація: `docs/api-contract.md`, `examples/response.json`.

Не змінено: формула GAEZ, ваги й пороги правил у `rules/personalization.json`, профілі `gaez_baseline`/`validated`.
