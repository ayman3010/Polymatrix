CREATE TABLE IF NOT EXISTS favorite_traders (
    user_id        VARCHAR(255) NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    wallet_address VARCHAR(42)  NOT NULL,
    name           VARCHAR(255) NOT NULL,
    avatar         TEXT         NULL,
    created_at     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, wallet_address)
);
