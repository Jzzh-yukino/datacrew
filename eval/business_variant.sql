-- Apply once to a disposable clone of the benchmark fixture.
BEGIN;

-- Alter payment attribution and make NULL, zero and exception branches observable.
UPDATE biz.orders SET GMV_amount = gmv_amount + 18.75 WHERE id % 19 = 0;
UPDATE biz.orders SET pay_amount = ROUND(pay_amount * 1.23, 2)
WHERE id % 11 = 0 AND order_status IN ('paid','refunded');
UPDATE biz.orders SET pay_time = NULL, pay_amount = 0
WHERE id % 113 = 0 AND order_status IN ('paid','refunded');
UPDATE biz.orders SET pay_time = created_at + interval '49 hours'
WHERE id % 31 = 0 AND order_status IN ('paid','refunded');
UPDATE biz.orders SET created_at = created_at + interval '2 days',
                      pay_time = pay_time + interval '2 days'
WHERE id % 37 = 0;

-- Rebalance segments and alter fanout, item quantities and event timing.
UPDATE biz.users SET channel_source = 'h5' WHERE id % 23 = 0;
UPDATE biz.users SET city = NULL WHERE id % 59 = 0;
UPDATE biz.products SET status = NULL WHERE id % 4 = 0;
UPDATE biz.products SET list_price = list_price + 17.50 WHERE id % 3 = 0;
UPDATE biz.order_items SET quantity = quantity + 2, price = price * 0.80 WHERE id % 17 = 0;
UPDATE biz.traffic_logs SET user_id = NULL WHERE id % 29 = 0;
UPDATE biz.traffic_logs SET ts = ts + interval '36 hours' WHERE id % 13 = 0;

-- Add exact boundaries and outside-scope sentinel rows.
WITH windows(start_day, end_day, city, channel) AS (
    VALUES (DATE '2026-02-17', DATE '2026-02-24', '北京', 'app'),
           (DATE '2026-04-10', DATE '2026-04-17', '上海', 'miniapp'),
           (DATE '2026-06-15', DATE '2026-06-22', '广州', 'h5'),
           (DATE '2025-11-05', DATE '2025-11-12', '深圳', 'app')
)
INSERT INTO biz.orders (user_id, channel, gmv_amount, pay_amount, order_status, created_at, pay_time)
SELECT (SELECT MIN(id) FROM biz.users WHERE users.city = w.city), w.channel, 43210, 43100,
       'paid', point.at, point.at + interval '2 hours'
FROM windows w CROSS JOIN LATERAL (VALUES (w.start_day::timestamp), (w.end_day::timestamp)) point(at);

WITH company AS (
    INSERT INTO iam.tenants (name, reader_role)
    VALUES ('Benchmark isolation sentinel', 'benchmark_hidden_reader') RETURNING id
), person AS (
    INSERT INTO biz.users (tenant_id, name, city, channel_source)
    SELECT id, 'Synthetic hidden customer', '北京', 'app' FROM company RETURNING id, tenant_id
)
INSERT INTO biz.orders
    (tenant_id, user_id, channel, gmv_amount, pay_amount, order_status, created_at, pay_time)
SELECT tenant_id, id, 'app', 999999, 999999, 'paid', '2026-02-18 00:00+00', '2026-02-18 00:01+00'
FROM person;

COMMIT;
