"""内容创作段：图库、表情包、后台绘图、视觉检测与头像存储配置。"""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class GalleryConfig:
    """图库配置。"""

    capacity: Optional[int] = field(
        default=10,
        metadata={"description": "图库容量上限；为0时禁用图库管理工具"},
    )


@dataclass
class CreatorEmojiConfig:
    """表情包管理配置。"""

    allow_add: Optional[bool] = field(
        default=True,
        metadata={"description": "是否允许 Creator Agent 增加表情包（默认允许）"},
    )
    allow_delete: Optional[bool] = field(
        default=True,
        metadata={"description": "是否允许 Creator Agent 删除表情包（默认允许）"},
    )


@dataclass
class BackgroundDrawConfig:
    """后台绘图配置。"""

    background_enabled: Optional[bool] = field(
        default=True,
        metadata={"description": "是否启用后台绘图；关闭则回退到同步阻塞模式"},
    )
    cooldown_seconds: Optional[int] = field(
        default=60,
        metadata={"description": "绘图冷却秒数；同一管线上次绘图开始后此时间内不可再次提交"},
    )


@dataclass
class ImageCreationConfig:
    """图像创作配置（生图、图库、表情包）。"""

    enabled: bool = field(
        default=True,
        metadata={
            "description": "是否启用图像创作功能（图库 / 表情包增删 / AI 绘图）；"
            "默认开启：表情包管理开箱可用，AI 绘图另需分配 creator_image_models"
        },
    )
    gallery: GalleryConfig = field(default_factory=GalleryConfig)
    emoji: CreatorEmojiConfig = field(default_factory=CreatorEmojiConfig)
    drawing: BackgroundDrawConfig = field(default_factory=BackgroundDrawConfig)
    image_inspect_enabled: bool = field(
        default=False,
        metadata={
            "description": "是否启用生图检查工具 inspect_image（需视觉模型支持）；"
            "关闭时工具不注册不注入提示词，开启后动态注入"
        },
    )


@dataclass
class VisionDetect:
    """本地视觉检测(ONNX/YOLO)配置。

    模型文件放入 models_dir 目录(每个 .onnx 一个模型),程序自动维护
    index_file 索引骨架(models.toml),用户只需在索引中填写每个模型的
    id/name/description,AI 即可依据 description 主动选择模型。
    运行 `neobot init` 可随时重新扫描模型目录。
    """

    enabled: bool = field(
        default=True,
        metadata={"description": "是否启用本地视觉检测服务；关闭后 skill 不注册"},
    )
    models_dir: str = field(
        default="./data/vision_detect/models",
        metadata={"description": "ONNX 模型文件目录（相对 data 目录）"},
    )
    index_file: str = field(
        default="./data/vision_detect/models.toml",
        metadata={"description": "模型索引文件（相对 data 目录，程序自动生成骨架）"},
    )
    auto_refresh: bool = field(
        default=True,
        metadata={"description": "每次调用前检查模型目录/索引变化并热重载"},
    )


@dataclass
class AvatarsConfig:
    """本体级用户头像存储（spec(5) §4.9 / R33–R37）。"""

    enabled: bool = field(
        default=True,
        metadata={
            "description": "是否启用用户头像的本地存储与惰性刷新；关闭后不做过期判定、"
            "不发起下载，已有头像仍可被卡片读取",
        },
    )
