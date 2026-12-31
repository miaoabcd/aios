"""Project-owned production briefs used when a user commissions a named product."""

import re
import unicodedata
from operator import not_
from typing import Annotated, Literal

from pydantic import Field, model_validator
from pymongo.database import Database

from core.documents import Document
from core.identifiers import Name, SkillName
from core.team_policy import PolicyModel, Role, TeamRequest

Label = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[\w][\w -]*$")]
FileName = Annotated[str, Field(min_length=3, max_length=120, pattern=r"^[\w-]+[\w.-]*\.[a-zA-Z0-9]+$")]
Pattern = Annotated[str, Field(min_length=3, max_length=120, pattern=r"^[\w-]+[\w.*-]*\.[a-zA-Z0-9]+$")]


class ProductConflict(ValueError):
    """The requested external delivery is outside this workspace's catalog."""


def _absent(value: object) -> bool:
    return value is None


ArticleReviewRounds = Annotated[int, Field(strict=True, ge=1, le=6)]


class PinnedSkill(PolicyModel):
    skill: SkillName
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RequiredPolish(PinnedSkill):
    rewrite_worker: Name | None = Field(default=None, exclude_if=_absent)
    route_revisions: bool = Field(default=False, strict=True, exclude_if=not_)

    @model_validator(mode="after")
    def independent_editor(self):
        if self.route_revisions and not self.rewrite_worker:
            raise ValueError("Language repairs require an independent rewrite worker")
        return self


def valid_rewrite(original: str, rewritten: str) -> bool:
    """Require changed wording outside protected material. The reviewer judges quality."""
    protected = re.compile(
        r'https?://[^\s)>\]]+|“[^”\n]+”|"[^"\n]+"|(?<!\w)‘[^’\n]+’(?!\w)|'
        + r"(?<!\w)'[^'\n]+'(?!\w)|\x60[^\x60\n]+\x60|[-+−]?[$€£¥]?\d+(?:[.,:/]\d+)*%?"
    )
    if sorted(protected.findall(original)) != sorted(protected.findall(rewritten)):
        return False

    def words(text: str) -> str:
        plain = unicodedata.normalize("NFKC", protected.sub(" ", text)).casefold()
        return "".join(c for c in plain if c.isalpha())

    after = words(rewritten)
    return bool(after) and after != words(original)


class PostResearch(PolicyModel):
    feed_minimum: int | None = Field(default=None, strict=True, ge=1, le=10, exclude_if=_absent)
    include_all: bool = Field(default=False, strict=True, exclude_if=not_)
    worker: Name
    skills: tuple[SkillName, ...] = Field(min_length=1, max_length=16)


class EditorialTeam(PolicyModel):
    post_research: PostResearch | None = Field(default=None, exclude_if=_absent)
    writer: Name
    fact_checker: Name
    archive_rejected: bool = False
    review_each_post: bool = False
    designer: Name | None = None
    illustrated_pdf: bool = Field(default=False, strict=True, exclude_if=not_)
    publish_html: bool = Field(default=False, strict=True, exclude_if=not_)
    article_bundle: bool = Field(default=False, strict=True, exclude_if=not_)
    article_title_filenames: bool = Field(default=False, strict=True, exclude_if=not_)
    review_rounds: ArticleReviewRounds | None = Field(default=None, exclude_if=_absent)
    required_polish: RequiredPolish | None = Field(default=None, exclude_if=_absent)
    # Read previously stored contracts; new products select delivery_subfolder at product level.
    separate_longform_folder: bool = Field(default=False, exclude_if=not_)
    language: Label | None = Field(default=None, exclude_if=_absent)
    stage_instructions: dict[Literal["operator", "researcher", "architect"], Annotated[str, Field(min_length=1, max_length=1600)]] | None = Field(default=None, exclude_if=_absent)
    post_character_limit: int | None = Field(default=None, strict=True, ge=1, le=120000, exclude_if=_absent)
    post_format: Literal["x_with_source"] | None = Field(default=None, exclude_if=_absent)
    source_index_name: Annotated[str, Field(pattern=r"^[\w-][\w .-]{0,99}\.md$")] | None = Field(default=None, exclude_if=_absent)
    stage_skills: dict[Literal["operator", "researcher", "architect"], tuple[SkillName, ...]] | None = Field(default=None, exclude_if=_absent)

    @model_validator(mode="after")
    def independent(self):
        if self.required_polish and not (self.designer or self.review_each_post):
            raise ValueError("Independent polishing requires a designed article or individually reviewed posts")
        if (self.illustrated_pdf or self.publish_html or self.article_title_filenames) and (not self.designer or self.review_each_post):
            raise ValueError("Article export settings require a long article with a designer")
        if self.review_rounds is not None and self.review_each_post:
            raise ValueError("Article review rounds require a long-form editorial product")
        if self.post_format and (not self.review_each_post or not self.post_character_limit or self.post_character_limit > 255):
            raise ValueError("Linked X posts require per-item review and a body limit of 1–255 weighted characters")
        if (self.post_character_limit or self.source_index_name) and not self.review_each_post:
            raise ValueError("Post limits and the batch index require per-item review")
        members = [self.writer, self.fact_checker, *([self.designer] if self.designer else [])]
        if self.required_polish and self.required_polish.rewrite_worker:
            members.append(self.required_polish.rewrite_worker)
        if self.post_research:
            if not self.review_each_post:
                raise ValueError("Independent topic selection needs per-post review")
            members.append(self.post_research.worker)
        if len(set(members)) != len(members):
            raise ValueError("Editorial stages require distinct workers")
        return self


def source_note(name: str) -> bool:
    return bool(
        re.search(r"(?:^|[-_])sources?(?:[-_]notes)?\.md$", name, re.IGNORECASE)
    )


class ProjectProduct(PolicyModel):
    required_stage_skills: tuple[PinnedSkill, ...] = Field(default=(), exclude_if=not_)
    pitch_skill: PinnedSkill | None = Field(default=None, exclude_if=_absent)
    workspace_copy: bool = Field(default=False, strict=True, exclude_if=not_)
    delivery_parent: Label | None = Field(default=None, exclude_if=_absent)
    delivery_subfolder: Label | None = Field(default=None, exclude_if=_absent)
    editorial: EditorialTeam | None = Field(default=None, exclude_if=_absent)
    stage_skills: dict[Role, tuple[SkillName, ...]] | None = Field(default=None, exclude_if=_absent)
    names: tuple[Label, ...] = Field(min_length=1, max_length=12)
    instructions: str = Field(min_length=1, max_length=1600)
    files: tuple[FileName, ...] = Field(min_length=1, max_length=11)
    schedule_files: tuple[Pattern, ...] = Field(default=(), max_length=12)
    browser: Annotated[str, Field(pattern=r"^browser:[A-Za-z0-9_-]{1,80}$")] | None = None

    @model_validator(mode="after")
    def editorial_browser(self):
        assignments = self.editorial.stage_skills if self.editorial else self.stage_skills
        assigned = {n for group in (assignments or {}).values() for n in group}
        pins = {pin.skill for pin in self.required_stage_skills}
        if len(pins) != len(self.required_stage_skills) or not pins <= assigned:
            raise ValueError("Each required skill must be unique and assigned to a stage")
        if self.editorial and self.editorial.article_bundle and (
            not self.editorial.article_title_filenames or self.editorial.separate_longform_folder
            or len(self.files) != 2 or sum(map(source_note, self.files)) != 1
        ):
            raise ValueError("An article bundle requires title exports, an article, a source note and no legacy folder")
        if self.delivery_parent and self.editorial and self.editorial.separate_longform_folder:
            raise ValueError("Do not combine a product parent with the legacy long-form folder")
        for folder in (self.delivery_parent, self.delivery_subfolder):
            if folder and (folder.strip() != folder or folder == "退稿" or len(folder.encode()) > 255):
                raise ValueError("Choose a distinct product folder without surrounding spaces")
        if self.editorial and self.stage_skills is not None:
            raise ValueError("Use editorial.stage_skills for an editorial product")
        if self.editorial and not self.browser:
            raise ValueError("Reviewed publications require a project browser")
        if self.editorial and self.editorial.review_each_post:
            research = self.editorial.post_research
            if research and research.feed_minimum and research.feed_minimum >= len(self.files):
                raise ValueError("A source target cannot exceed the post count")
            notes = [n for n in self.files if source_note(n)]
            if research and research.include_all and any(re.fullmatch(r"extra-post-\d+\.md", n) for n in self.files):
                raise ValueError("Extra post filenames are reserved for expanded scheduled batches")
            if (self.editorial.designer or self.schedule_files or len(notes) != 1 or len(self.files) < 2
                    or any(not n.endswith(".md") for n in self.files)):
                raise ValueError("Per-post review requires fixed Markdown posts and one source note")
        elif len(self.files) > 10:
            raise ValueError("Only per-post review can add a source note to ten files")
        return self

    def workflow(self, task: TeamRequest) -> TeamRequest:
        if not self.editorial:
            return task
        members: dict[Role, str] = {"operator": self.editorial.writer, "researcher": self.editorial.fact_checker}
        if self.editorial.designer:
            members["architect"] = self.editorial.designer
        if task.mode == "editorial":
            if set(task.assignments) - set(members):
                raise ProductConflict("所选角色与该成品的制作流程不符。")
            members.update(task.assignments)
        if self.editorial.required_polish and self.editorial.required_polish.rewrite_worker in members.values():
            raise ProductConflict("改写人不能兼任本轮的其他制作角色。")
        if self.editorial.post_research and (
            self.editorial.post_research.worker in members.values() or task.data_class != "public" or task.account_reads
        ):
            raise ProductConflict("独立选题只支持公开资料，且选题人不能兼任作者或审核员。")
        if len(set(members.values())) != len(members):
            raise ProductConflict("撰稿、审核和设计须使用不同的 Worker。")
        return TeamRequest.model_validate({**task.model_dump(), "mode": "editorial", "kind": "browser",
                                           "resources": [self.browser], "single_role": None, "assignments": members})

    def commission(self, task: TeamRequest) -> TeamRequest:
        objective = (task.objective + "\n\nProject delivery brief:\n" + self.instructions
                     + "\nDeliver exactly these finished files: " + ", ".join(self.files))
        fields = task.model_dump(mode="json")
        if self.browser and not task.resources and task.kind in (None, "browser"):
            fields.update(resources=[self.browser], kind="browser", mode=task.mode or "single")
        return self.workflow(TeamRequest.model_validate({**fields, "objective": objective, "deliverable_kind": "files"}))


# A production verb must govern a registered product. Questions, instructions about
# the writing process and requests for chat-only output do not authorize an export.
_CHAT = re.compile(r"[?？]|(?:别|不|无需).{0,8}(?:传|交付|保存|归档|同步|写文件)|(?:等我|待我|经我).{0,8}(?:确认|批准|同意)|"
                   + r"仅.{0,6}(?:聊天|回复)|只.{0,5}(?:聊天|回复)|怎么|如何|是否|为什么|"
                   + r"\b(?:how|why|whether|example of|(?:do not|don't|never) (?:upload|save|deliver)|"
                   + r"without (?:uploading|saving)|no uploads?|chat only|in chat|after my approval)\b", re.IGNORECASE)
_WRITE = re.compile(r"^(?:(?:请|麻烦|帮我|给我|先|再)\s*)*(?:(?:根据|围绕|针对|基于)[^，,。!?？\n]{1,100}[，,]\s*(?:请|帮我|给我)?)?"
                    + r"(?:写(?:作|出)?|撰写|起草|生成|制作|整理|收集|准备|创作|做|来)"
                    + r"\s*(?:一?[篇条份个组]|几[篇条份])?\s*(?:英文|英语)?\s*|"
                    + r"^(?:please\s+)?(?:write|draft|create|prepare|collect|compile|produce)\s+(?:(?:me|a|an|the|some|english)\s+)*", re.IGNORECASE)


class ProjectProducts(PolicyModel):
    # Optional project-owned list of permitted shared topic schedule names.
    topic_series: tuple[Name, ...] | None = Field(default=None, exclude_if=_absent)
    products: tuple[ProjectProduct, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def distinct_names(self):
        if self.topic_series is not None and len(self.topic_series) != len(set(self.topic_series)):
            raise ValueError("Topic series names must be unique")
        names = [name.strip().casefold() for product in self.products for name in product.names]
        if len(names) != len(set(names)) or any(len(p.files) != len(set(p.files)) for p in self.products):
            raise ValueError("Project products require distinct names and filenames")
        return self

    @classmethod
    def load(cls, db: Database[Document], workspace: str) -> "ProjectProducts":
        row = db.project_briefs.find_one({"_id": workspace}, {"products": 1, "topic_series": 1, "_id": 0})
        return cls.model_validate(row or {})

    def match(self, task: TeamRequest) -> ProjectProduct | None:
        if "deliverable_kind" in task.model_fields_set and task.deliverable_kind != "files":
            return None
        text = task.objective.strip()
        verb = _WRITE.match(text)
        # In an explicit commission, “about how …” introduces its subject.
        intent = re.sub(r"\b(?:about|explaining|exploring)\s+(?:how|why|whether)\b|(?:关于|讨论|解释)(?:如何|为何|为什么|是否)", "", text, flags=re.IGNORECASE)
        if not verb or _CHAT.search(intent):
            return None
        target = text[verb.end():]
        for product in self.products:
            for name in product.names:
                noun = re.escape(name)
                if re.match(r"(?:关于[^。！？\n]{1,180}的)?" + noun
                            + r"(?:$|[\s:：，,。.!！]|关于|围绕|讲讲|介绍一下|讨论一下)", target, re.IGNORECASE):
                    return product
        return None


def scheduled_filename(name: str, patterns: list[str]) -> bool:
    return any(re.fullmatch(re.escape(pattern).replace(r"\*", "[a-zA-Z0-9_-]+"), name) for pattern in patterns)
