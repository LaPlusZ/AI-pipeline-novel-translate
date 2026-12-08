from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Book(Base):
    __tablename__ = "books"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    source_hash: Mapped[str] = mapped_column(String(64))
    source_path: Mapped[str] = mapped_column(Text)
    chapters: Mapped[list["Chapter"]] = relationship(order_by="Chapter.number", cascade="all, delete-orphan")


class BookStyle(Base):
    __tablename__ = "book_styles"
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"), primary_key=True)
    guide: Mapped[str] = mapped_column(Text, default="")
    examples: Mapped[str] = mapped_column(Text, default="[]")
    version: Mapped[int] = mapped_column(Integer, default=1)


class Chapter(Base):
    __tablename__ = "chapters"
    __table_args__ = (UniqueConstraint("book_id", "number"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    number: Mapped[int]
    title: Mapped[str] = mapped_column(Text)
    paragraphs: Mapped[list["Paragraph"]] = relationship(order_by="Paragraph.number", cascade="all, delete-orphan")
    chunks: Mapped[list["Chunk"]] = relationship(order_by="Chunk.number", cascade="all, delete-orphan")


class EntityScan(Base):
    __tablename__ = "entity_scans"
    chapter_id: Mapped[int] = mapped_column(ForeignKey("chapters.id"), primary_key=True)
    source_hash: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(16))


class Paragraph(Base):
    __tablename__ = "paragraphs"
    __table_args__ = (UniqueConstraint("chapter_id", "number"), UniqueConstraint("stable_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    chapter_id: Mapped[int] = mapped_column(ForeignKey("chapters.id"))
    number: Mapped[int]
    stable_id: Mapped[str] = mapped_column(String(100))
    text: Mapped[str] = mapped_column(Text)
    source_hash: Mapped[str] = mapped_column(String(64))


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("chapter_id", "number"),
        Index("ix_chunks_status", "status"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    chapter_id: Mapped[int] = mapped_column(ForeignKey("chapters.id"))
    number: Mapped[int]
    paragraph_ids: Mapped[str] = mapped_column(Text)  # JSON stable IDs
    source_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    prompt_version: Mapped[str] = mapped_column(String(32), default="1")
    model_version: Mapped[str] = mapped_column(String(255), default="")


class TranslationRow(Base):
    __tablename__ = "translations"
    paragraph_id: Mapped[int] = mapped_column(ForeignKey("paragraphs.id"), primary_key=True)
    chunk_id: Mapped[int] = mapped_column(ForeignKey("chunks.id"))
    text: Mapped[str] = mapped_column(Text)


class TranslationRevision(Base):
    __tablename__ = "translation_revisions"
    __table_args__ = (
        Index("ix_translation_revisions_paragraph_id", "paragraph_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    paragraph_id: Mapped[int] = mapped_column(ForeignKey("paragraphs.id"))
    previous_text: Mapped[str] = mapped_column(Text)
    new_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40))


class Character(Base):
    __tablename__ = "characters"
    __table_args__ = (UniqueConstraint("book_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    name: Mapped[str] = mapped_column(String(255))
    thai_name: Mapped[str] = mapped_column(String(255), default="")
    aliases: Mapped[str] = mapped_column(Text, default="[]")
    speech_notes: Mapped[str] = mapped_column(Text, default="")
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    source_chapter: Mapped[int]


class Glossary(Base):
    __tablename__ = "glossary"
    __table_args__ = (UniqueConstraint("book_id", "term"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    term: Mapped[str] = mapped_column(String(255))
    thai: Mapped[str] = mapped_column(String(255))
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    source_chapter: Mapped[int]


class GlossaryRule(Base):
    __tablename__ = "glossary_rules"
    glossary_id: Mapped[int] = mapped_column(ForeignKey("glossary.id"), primary_key=True)
    use_when: Mapped[str] = mapped_column(Text)
    avoid_when: Mapped[str] = mapped_column(Text, default="")


class ApprovedMessage(Base):
    __tablename__ = "approved_messages"
    __table_args__ = (UniqueConstraint("book_id", "source"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    source: Mapped[str] = mapped_column(Text)
    thai: Mapped[str] = mapped_column(Text)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ChapterSummary(Base):
    __tablename__ = "chapter_summaries"
    __table_args__ = (
        UniqueConstraint("chapter_id"),
        Index("ix_chapter_summaries_book_id_chapter_number", "book_id", "chapter_number"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    chapter_id: Mapped[int] = mapped_column(ForeignKey("chapters.id"))
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    chapter_number: Mapped[int]
    summary: Mapped[str] = mapped_column(Text)


class TranslationJob(Base):
    __tablename__ = "translation_jobs"
    __table_args__ = (
        Index("ix_translation_jobs_book_id_status", "book_id", "status"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    start_chapter: Mapped[int]
    end_chapter: Mapped[int]
    cloud_only: Mapped[bool]
    status: Mapped[str] = mapped_column(String(16), default="running")


class LLMUsage(Base):
    __tablename__ = "llm_usage"
    __table_args__ = (
        Index("ix_llm_usage_book_id", "book_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    chunk_id: Mapped[int | None] = mapped_column(ForeignKey("chunks.id"), nullable=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"))
    provider: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(255))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)

