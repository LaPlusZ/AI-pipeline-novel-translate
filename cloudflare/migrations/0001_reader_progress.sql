CREATE TABLE IF NOT EXISTS reader_state (
  email TEXT NOT NULL,
  book TEXT NOT NULL,
  chapter INTEGER NOT NULL,
  scroll INTEGER NOT NULL,
  PRIMARY KEY (email, book)
);

CREATE TABLE IF NOT EXISTS reader_read (
  email TEXT NOT NULL,
  book TEXT NOT NULL,
  chapter INTEGER NOT NULL,
  is_read INTEGER NOT NULL,
  PRIMARY KEY (email, book, chapter)
);
