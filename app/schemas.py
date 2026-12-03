"""请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, model_validator

Side = Literal["left", "right"]


class TeamSetup(BaseModel):
    left: str = Field(..., min_length=1, description="左区队员名称")
    right: str = Field(..., min_length=1, description="右区队员名称")


class CreateGameRequest(BaseModel):
    team1: TeamSetup = Field(..., description="1 队初始左右站位")
    team2: TeamSetup = Field(..., description="2 队初始左右站位")
    first_server_team: Literal[1, 2] = Field(..., description="首发队")

    @model_validator(mode="after")
    def unique_players(self) -> CreateGameRequest:
        names = [self.team1.left, self.team1.right, self.team2.left, self.team2.right]
        if len(set(names)) != 4:
            raise ValueError("四名队员名称必须两两不同")
        return self


class RallyRequest(BaseModel):
    winner: Literal[1, 2] = Field(..., description="本球胜方队伍")


class CorrectionRequest(BaseModel):
    new_winner: Literal[1, 2] = Field(..., description="更正后的胜方队伍")


class PlayerInfo(BaseModel):
    team: int
    side: Side
    player: str


class TeamPositions(BaseModel):
    left: str
    right: str


class ScoreboardResponse(BaseModel):
    game_id: int
    # 同一入账状态：已入账并生效的球数；调用方据此判断是否为同一次读取
    entry_seq: int
    score: dict[int, int]
    positions: dict[int, TeamPositions]
    next_server: PlayerInfo | None
    next_receiver: PlayerInfo | None
    ended: bool
    winner_team: int | None
    end_reason: str | None


class RallyOut(BaseModel):
    id: int
    seq: int
    winner: int
    created_at: str


class CorrectionOut(BaseModel):
    game_id: int
    rally_seq: int
    old_winner: int
    new_winner: int
    accepted: bool
    reject_reason: str | None
    first_extraneous_seq: int | None = None
    scoreboard: ScoreboardResponse


class GameCreatedOut(BaseModel):
    game_id: int
    scoreboard: ScoreboardResponse


# ---------- 批量叫场 ----------


class CourtCallRequest(BaseModel):
    """前台批量叫场请求。

    ``courts`` 为场地号列表；``games`` 为按候场先后排列的局号列表，
    最多 12 局。为兼容前台不同命名，场地号也接受 ``court_numbers``，
    局号也接受 ``game_ids`` / ``game_numbers`` / ``queue``。
    """

    courts: list[int] = Field(
        ...,
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices(
            "courts", "court_numbers", "court_list", "court_numbers_list"
        ),
        description="场地号列表（请求顺序即场地分配的优先顺序）",
    )
    games: list[int] = Field(
        ...,
        min_length=1,
        max_length=12,
        validation_alias=AliasChoices(
            "games", "game_ids", "game_numbers", "game_list", "queue"
        ),
        description="按候场先后排列的局号列表，最多 12 局",
    )

    @model_validator(mode="after")
    def validate_lists(self) -> CourtCallRequest:
        if any(c <= 0 for c in self.courts):
            raise ValueError("场地号必须为正整数")
        if len(set(self.courts)) != len(self.courts):
            raise ValueError("场地号列表中不得重复")
        if any(g <= 0 for g in self.games):
            raise ValueError("局号必须为正整数")
        if len(set(self.games)) != len(self.games):
            raise ValueError("候场局号列表中不得重复同一局")
        return self


class CalledGameOut(BaseModel):
    game_id: int = Field(..., description="叫到的局号")
    court_no: int = Field(..., description="分配到的场地号")
    queue_position: int = Field(..., description="在候场列表中的位置（从 1 起）")
    players: list[str] = Field(..., description="该局四名登记球员（按登记站位顺序）")


class SkippedGameOut(BaseModel):
    game_id: int
    queue_position: int
    reason: str = Field(
        ...,
        description=(
            "未叫原因：game_missing/already_scored/already_called/"
            "player_occupied/player_conflict_in_batch/court_shortage/"
            "not_in_optimal_group"
        ),
    )
    detail: str | None = None


class CourtCallBatchOut(BaseModel):
    batch_id: int
    requested_courts: list[int]
    queue: list[int]
    selected_count: int
    calls: list[CalledGameOut] = Field(default_factory=list)
    skipped: list[SkippedGameOut] = Field(default_factory=list)


class CourtHoldOut(BaseModel):
    court_no: int
    game_id: int
    batch_id: int


class PlayerHoldOut(BaseModel):
    player: str
    game_id: int
    court_no: int
    batch_id: int


class CourtOccupancyOut(BaseModel):
    courts: list[CourtHoldOut] = Field(default_factory=list)
    players: list[PlayerHoldOut] = Field(default_factory=list)


class CourtCallBatchDetailOut(BaseModel):
    batch_id: int
    requested_courts: list[int]
    requested_games: list[int]
    selected_count: int
    created_at: str
    calls: list[CalledGameOut] = Field(default_factory=list)
