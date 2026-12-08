from pydantic import BaseModel, ConfigDict, Field
from typing import Annotated, Literal


class Translation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraph_id: str
    text: str


class TranslationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraphs: list[Translation]


class CharacterSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=255)
    thai_name: str = Field(default="", max_length=255)
    aliases: list[Annotated[str, Field(max_length=255)]] = Field(default_factory=list, max_length=20)
    speech_notes: str = Field(default="", max_length=2000)


class GlossarySuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    term: str = Field(max_length=255)
    thai: str = Field(max_length=255)


class EntityResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    characters: list[CharacterSuggestion] = Field(default_factory=list, max_length=100)
    glossary: list[GlossarySuggestion] = Field(default_factory=list, max_length=100)


class SummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(max_length=4000)


class DiscoveredEntity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraph_id: str
    original: str = Field(min_length=1, max_length=255)
    thai: str = Field(min_length=1, max_length=255)
    source_quote: str = Field(min_length=1, max_length=2000)


class DiscoveryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    characters: list[DiscoveredEntity] = Field(max_length=40)
    glossary: list[DiscoveredEntity] = Field(max_length=40)


class QualityFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraph_id: str
    category: Literal["omission", "negation", "number", "speaker", "pronoun", "meaning", "fluency"]
    confidence: Literal["possible", "likely"]
    source_quote: str = Field(min_length=1, max_length=2000)
    translation_quote: str = Field(max_length=2000)
    reason: str = Field(min_length=1, max_length=2000)
    suggestion: str = Field(min_length=1, max_length=2000)


class QualityReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    findings: list[QualityFinding] = Field(max_length=30)


class TermDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraph_id: str
    term: str
    sense: Literal["apply", "other", "uncertain"]
    source_quote: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=1000)


class TermResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[TermDecision] = Field(max_length=500)


class SceneEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraph_id: str
    translation_quote: str = Field(min_length=1, max_length=2000)


class SceneFinding(SceneEvidence):
    category: Literal["rhythm", "repetition", "dialogue", "register", "cohesion"]
    confidence: Literal["possible", "likely"]
    related: list[SceneEvidence] = Field(default_factory=list, max_length=5)
    reason: str = Field(min_length=1, max_length=2000)
    suggestion: str = Field(min_length=1, max_length=2000)


class SceneReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    findings: list[SceneFinding] = Field(max_length=20)


class SceneDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paragraph_id: str
    accepted: bool = Field(strict=True)
    text: str = Field(max_length=50000)
    reason: str = Field(min_length=1, max_length=2000)


class SceneResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[SceneDecision] = Field(max_length=20)

