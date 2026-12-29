INSERT INTO rate_limits (channel, capacity, per_minute, tokens, updated_at) VALUES
    ('email',    20, 600, 20, 0),
    ('sms',      10, 120, 10, 0),
    ('whatsapp',  5,  60,  5, 0);
