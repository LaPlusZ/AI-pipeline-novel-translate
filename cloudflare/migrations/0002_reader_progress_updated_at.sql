CREATE TABLE IF NOT EXISTS reader_state_meta (
  email TEXT NOT NULL,
  book TEXT NOT NULL,
  updated_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (email, book)
);
