from pydantic import BaseModel, ConfigDict, Field


class Translation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraph_id: str
    text: str


class TranslationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraphs: list[Translation]


class CharacterSuggestion(BaseModel):
    name: str
    thai_name: str = ""
    aliases: list[str] = Field(default_factory=list)
    speech_notes: str = ""


class GlossarySuggestion(BaseModel):
    term: str
    thai: str


class EntityResponse(BaseModel):
    characters: list[CharacterSuggestion] = Field(default_factory=list)
    glossary: list[GlossarySuggestion] = Field(default_factory=list)


class SummaryResponse(BaseModel):
    summary: str

