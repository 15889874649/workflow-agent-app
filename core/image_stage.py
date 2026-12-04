"""生图阶段 · 引擎接口（任务规划 + 两种生图来源 + 落位/缩略图）。

规则沿用 v61 / 旧应用已定口径：
- 生成顺序固定：角色 → 场景 → 道具（先场景后道具，道具图要参照场景的光色基调）；
- 只给 number_assets 标了 generate_image 的资产排任务（道具筛选在编号阶段已定：
  角色/场景必生图，道具只给出场 ≥2 组或关键道具）；
- 每类资产用项目参数指定的参考图版式（工作流包 templates/layouts/<id>.yaml，
  由调用方把版式目录传进来，本模块不写死路径）：
  版式给出画幅 aspect 与分区 partitions，拼进生图提示词；
- 道具版式自带硬规范（纯色无缝背景、单物体、无人手、产品图打光），随版式走。

Provider 接口：任何生图来源实现 generate(job, dest_path) -> dict 即可接入，
返回 dict 会记进落位清单（含 source/note，供状态如实标注图片来源）。
- ReuseImageProvider：复用既有图片文件（《把星星放回去》首跑用它落位此前
  交付工程包里的 3 张 PNG，状态里标注「既有图片复用，非本轮新生成」）。
- ApiImageProvider：真实生图 API（OpenAI 兼容 POST /images/generations），
  已对接配置档 xinnanz_image（默认模型 gpt-image-2.6，用户指定，¥0.02/张）。
  失败按 config/auth/balance/model/size/api 分类抛 ImageGenerationError，
  单次调用不重试——生图要花真钱，错误先上报给人看，不许自动轰炸。
当前用哪个 provider 由 config/app.yaml 的 image_provider 决定（见
build_provider），默认 reuse（行为与首跑一致）。
"""
from __future__ import annotations

import base64
import io
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

from . import zzdh
from .api_client import TransportResponse, default_transport
from .config_loader import APP_ROOT, ApiProfile, load_config

TYPE_ORDER = ("character", "location", "item")
LAYOUT_PARAM = {"character": "layout_character", "location": "layout_location",
                "item": "layout_item"}


class ImageGenerationError(RuntimeError):
    """生图失败（带分类）。kind 取值：

    config  —— 本地配置问题（没指定配置档、配置档不存在、未配置密钥、画幅无法识别）
    auth    —— 鉴权失败（HTTP 401/403 或服务端明示 key 无效）
    balance —— 余额不足 / 配额耗尽（HTTP 402 或服务端明示 insufficient/balance/余额）
    model   —— 模型不存在（HTTP 404 或服务端明示 model not found）
    size    —— 服务端拒绝所传 size（服务端原文随消息带回，不静默换尺寸重试）
    api     —— 其它服务端/网络错误（服务端原文随消息带回）
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


# aspect → size 映射口径：长边 1536、两边取 16 的倍数，与 gpt-image 系列
# 常见尺寸（1024x1024 / 1536x1024 / 1024x1536）同一量级；16:9 与 9:16
# 按此口径即 1536x864 / 864x1536。映射表可由 provider 构造参数或
# app.yaml 的 image_size_map 覆盖；表外比例按长边 1536 等比换算。
DEFAULT_SIZE_MAP = {"16:9": "1536x864", "9:16": "864x1536", "1:1": "1024x1024"}


def size_for_aspect(aspect: Any, size_map: Optional[dict] = None) -> str:
    """把版式画幅（如 "16:9"）映射成生图接口的 size 字符串。"""
    table = {**DEFAULT_SIZE_MAP, **(size_map or {})}
    a = str(aspect or "").strip()
    if a in table:
        return str(table[a])
    try:
        w_s, h_s = a.split(":")
        w_r, h_r = float(w_s), float(h_s)
        if w_r <= 0 or h_r <= 0:
            raise ValueError
    except Exception:
        raise ImageGenerationError(
            "config", f"无法识别的画幅 aspect={aspect!r}，且不在尺寸映射表里")
    if w_r >= h_r:
        w, h = 1536, round(1536 * h_r / w_r)
    else:
        w, h = round(1536 * w_r / h_r), 1536
    w = max(256, int(round(w / 16)) * 16)
    h = max(256, int(round(h / 16)) * 16)
    return f"{w}x{h}"


def _server_message(status: int, json_data: Optional[dict]) -> str:
    """从错误响应里提取服务端原文（提取不到就回 HTTP 状态）。"""
    if isinstance(json_data, dict):
        err = json_data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(err, str) and err:
            return err
        if json_data.get("message"):
            return str(json_data["message"])
        if json_data.get("raw"):
            return str(json_data["raw"])[:500]
    return f"HTTP {status}"


def _classify_error(status: int, message: str) -> str:
    low = message.lower()
    if status in (401, 403) or "invalid api key" in low \
            or "unauthorized" in low or "鉴权" in message:
        return "auth"
    if status == 402 or any(k in low for k in
                             ("insufficient", "balance", "quota", "billing")) \
            or "余额" in message or "欠费" in message:
        return "balance"
    if "size" in low or "尺寸" in message:
        return "size"
    if status == 404 or ("model" in low and ("not found" in low
                                             or "does not exist" in low)) \
            or "模型不存在" in message:
        return "model"
    return "api"


def _download_bytes(url: str, timeout: float = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "workflow-agent-app"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _raw_to_png_bytes(raw: bytes) -> bytes:
    """把接口返回的图片字节统一转成 PNG（与骨架命名口径一致）。"""
    from PIL import Image
    im = Image.open(io.BytesIO(raw))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def load_layout(layouts_dir: Path, layout_id: str) -> dict[str, Any]:
    """读版式 yaml（文件名必须等于 layout id，框架既有约定）。"""
    path = Path(layouts_dir) / f"{layout_id}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"版式不存在: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if data.get("id") != layout_id:
        raise ValueError(f"版式文件 {path.name} 的 id={data.get('id')!r} 与文件名不一致")
    return data


def build_image_prompt(asset: dict[str, Any], layout: dict[str, Any],
                       style_name: str = "") -> str:
    """生图提示词（给未来真实生图 API 用）：画风 + 资产描述 + 版式要求。

    道具的纯色背景等硬规范在版式 partitions 里，原文带入，不另编。
    """
    parts = []
    if style_name:
        parts.append(style_name)
    parts.append(str(asset.get("description") or ""))
    parts.append(f"版式：{layout.get('name', '')}，画幅 {layout.get('aspect', '')}，"
                 f"{layout.get('partitions', '')}")
    lock = str(asset.get("state_lock") or "")
    if lock and lock != "无":
        parts.append(f"锁定：{lock}")
    return "；".join(p for p in parts if p)


def plan_jobs(numbered: list[dict[str, Any]], params: dict[str, Any],
              layouts_dir: Path) -> list[dict[str, Any]]:
    """按 角色→场景→道具 顺序排出生图任务（只排 generate_image 的资产）。"""
    layouts: dict[str, dict[str, Any]] = {}
    jobs: list[dict[str, Any]] = []
    for type_en in TYPE_ORDER:
        group = [a for a in numbered
                 if a["type_en"] == type_en and a.get("generate_image")]
        if not group:
            continue
        layout_id = params.get(LAYOUT_PARAM[type_en], "")
        if layout_id not in layouts:
            layouts[layout_id] = load_layout(layouts_dir, layout_id)
        layout = layouts[layout_id]
        for a in sorted(group, key=lambda x: x["id"]):
            jobs.append({
                "framework_id": a.get("framework_id"),
                "num_id": a["id"],
                "type_en": type_en,
                "name": a["name"],
                "layout_id": layout_id,
                "layout_name": layout.get("name", ""),
                "aspect": layout.get("aspect", ""),
                "partitions": layout.get("partitions", ""),
                "target_rel": a["image"],
                "prompt": build_image_prompt(
                    a, layout, params.get("visual_style", "")),
            })
    return jobs


class ImageProvider:
    """生图来源接口：generate(job, dest_path) 把图片写到 dest_path，返回来源信息。"""

    name = "base"

    def generate(self, job: dict[str, Any], dest_path: Path) -> dict[str, Any]:
        raise NotImplementedError


class ReuseImageProvider(ImageProvider):
    """复用既有图片：mapping 是 {framework_id 或 资产名: 源文件路径}。

    落位时统一转成真 PNG（骨架命名是 .png），并在返回信息里如实标注来源，
    调用方据此把 image_status 写成「既有图片复用」，不冒充本轮新生成。
    """

    name = "reuse"

    def __init__(self, mapping: dict[str, str | Path]):
        self.mapping = {str(k): Path(v) for k, v in mapping.items()}

    def generate(self, job: dict[str, Any], dest_path: Path) -> dict[str, Any]:
        src = self.mapping.get(str(job.get("framework_id"))) \
            or self.mapping.get(str(job.get("name")))
        if src is None:
            raise FileNotFoundError(
                f"复用映射里没有资产「{job.get('name')}」（framework_id="
                f"{job.get('framework_id')}）的既有图片")
        if not src.exists():
            raise FileNotFoundError(f"既有图片不存在: {src}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(zzdh.to_png_bytes(src))
        return {"mode": "reuse", "source": str(src),
                "note": "既有图片复用，非本轮新生成"}


class ApiImageProvider(ImageProvider):
    """真实生图 API：OpenAI 兼容 POST {base_url}/images/generations。

    - profile：ApiProfile 对象，或 api_profiles.yaml 里的配置档名；
      密钥按配置档既定的 key_source 解析（config_loader.resolve_api_key）。
    - transport / downloader 可注入（与 api_client 同一套 transport 签名），
      供 mock 自检；缺省走 api_client.default_transport 与 urllib 下载。
    - 响应兼容两种形态：data[0].b64_json（解码）与 data[0].url（下载）。
    - 只调用一次：任何失败都分类抛 ImageGenerationError 并停，
      不重试、不静默换尺寸——生图按张计费（当前 ¥0.02/张），错误先给人看。
    """

    name = "api"

    def __init__(self, profile: Any = None, transport: Optional[Callable] = None,
                 downloader: Optional[Callable] = None,
                 size_map: Optional[dict] = None):
        self._profile_arg = profile
        self._profile: Optional[ApiProfile] = None
        self.transport = transport or default_transport
        self.downloader = downloader or _download_bytes
        self.size_map = size_map

    def _resolve_profile(self) -> ApiProfile:
        if self._profile is not None:
            return self._profile
        arg = self._profile_arg
        if isinstance(arg, ApiProfile):
            self._profile = arg
        elif isinstance(arg, str) and arg:
            cfg = load_config(APP_ROOT)
            prof = cfg.profiles.get(arg)
            if prof is None:
                raise ImageGenerationError(
                    "config", f"生图配置档 {arg!r} 在 api_profiles.yaml 里不存在")
            self._profile = prof
        else:
            raise ImageGenerationError(
                "config", "ApiImageProvider 未指定生图配置档（profile 为空）："
                          "请在 app.yaml 配置 image_provider/image_profile，"
                          "或构造时传入配置档")
        return self._profile

    def generate(self, job: dict[str, Any], dest_path: Path) -> dict[str, Any]:
        profile = self._resolve_profile()
        key = profile.resolve_api_key()
        if not key:
            raise ImageGenerationError(
                "config", f"生图配置档 {profile.name} 未配置密钥"
                          f"（key_source={profile.key_source}），无法调用生图 API")
        model = str(job.get("model") or profile.default_model or "")
        if not model:
            raise ImageGenerationError(
                "config", f"生图配置档 {profile.name} 没有 default_model，"
                          "job 也未指定 model")
        size = size_for_aspect(job.get("aspect", ""), self.size_map)
        body = {"model": model, "prompt": str(job.get("prompt") or ""),
                "size": size, "n": 1}
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {key}"}
        url = f"{profile.base_url}/images/generations"
        t0 = time.monotonic()
        try:
            resp: TransportResponse = self.transport(
                "POST", url, headers, body, False,
                timeout=profile.timeout_seconds)
        except ImageGenerationError:
            raise
        except Exception as e:
            raise ImageGenerationError(
                "api", f"生图请求发送失败（{profile.name}/{model}）：{e}") from e
        duration_ms = int((time.monotonic() - t0) * 1000)
        if resp.status >= 400 or not resp.json_data:
            msg = _server_message(resp.status, resp.json_data)
            kind = _classify_error(resp.status, msg)
            raise ImageGenerationError(
                kind, f"生图失败（{kind}，HTTP {resp.status}，"
                      f"{profile.name}/{model}，size={size}）：{msg}")
        data = resp.json_data.get("data") or []
        if not data or not isinstance(data[0], dict):
            raise ImageGenerationError(
                "api", f"生图响应缺少 data[0]（{profile.name}/{model}）："
                       f"{str(resp.json_data)[:300]}")
        item = data[0]
        if item.get("b64_json"):
            try:
                raw = base64.b64decode(str(item["b64_json"]))
            except Exception as e:
                raise ImageGenerationError(
                    "api", f"生图响应 b64_json 解码失败：{e}") from e
            form = "b64_json"
        elif item.get("url"):
            try:
                raw = self.downloader(str(item["url"]),
                                      timeout=profile.timeout_seconds)
            except Exception as e:
                raise ImageGenerationError(
                    "api", f"生图响应 url 下载失败：{e}") from e
            form = "url"
        else:
            raise ImageGenerationError(
                "api", f"生图响应 data[0] 里既无 b64_json 也无 url"
                       f"（{profile.name}/{model}）")
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(_raw_to_png_bytes(raw))
        return {"mode": "api",
                "source": f"api:{profile.name}/{model}",
                "note": f"真实生图 API 生成（profile={profile.name}，"
                        f"model={model}，size={size}，响应={form}）",
                "model": model, "size": size,
                "duration_ms": duration_ms, "response_form": form}


def place_images(zzdh_dir: Path, jobs: list[dict[str, Any]],
                 provider: ImageProvider) -> list[dict[str, Any]]:
    """逐个任务落位图片 + 生成缩略图，返回落位清单（含来源标注）。

    单个任务失败不中断其余任务，失败项在清单里标 status=failed 与原因，
    由调用方决定是否过闸（生图步状态据此如实记录）。
    """
    zzdh_dir = Path(zzdh_dir)
    manifest: list[dict[str, Any]] = []
    for job in jobs:
        dest = zzdh_dir / job["target_rel"]
        entry = {k: job.get(k) for k in
                 ("framework_id", "num_id", "type_en", "name", "layout_id",
                  "aspect", "target_rel")}
        try:
            info = provider.generate(job, dest)
            thumb = zzdh.make_thumbnail(zzdh_dir, dest)
            entry.update({"status": "done", "provider": provider.name,
                          "source": info.get("source", ""),
                          "note": info.get("note", ""),
                          "thumbnail": str(thumb.relative_to(zzdh_dir))})
            # 生图审计字段（ApiImageProvider 提供）：模型/尺寸/耗时/响应形态，
            # 随清单写进 artifacts/step7_images.json 留痕。
            for k in ("model", "size", "duration_ms", "response_form"):
                if info.get(k) is not None:
                    entry[k] = info[k]
        except Exception as e:  # 单张失败不拖垮整步，清单里如实记录
            entry.update({"status": "failed", "provider": provider.name,
                          "error": str(e)})
            if isinstance(e, ImageGenerationError):
                entry["error_kind"] = e.kind
        manifest.append(entry)
    return manifest


# ---------- provider 配置选型（app.yaml） ----------

def provider_kind(cfg) -> str:
    """当前配置选中的生图 provider：reuse（默认）或 api。"""
    app = cfg.app.get("app") or {}
    return str(app.get("image_provider", "reuse") or "reuse").strip().lower()


def build_provider(cfg, reuse_mapping: Optional[dict] = None) -> ImageProvider:
    """按 app.yaml 的 image_provider / image_profile 造 provider。

    api 模式下配置档不存在直接抛分类错误（config），不在运行时静默降级。
    """
    if provider_kind(cfg) == "api":
        app = cfg.app.get("app") or {}
        name = str(app.get("image_profile", "") or "")
        profile = cfg.profiles.get(name)
        if profile is None:
            raise ImageGenerationError(
                "config", f"app.yaml 的 image_profile={name!r} "
                          "在 api_profiles.yaml 里不存在")
        size_map = app.get("image_size_map") or None
        return ApiImageProvider(profile, size_map=size_map)
    return ReuseImageProvider(reuse_mapping or {})


def image_config_summary(cfg) -> dict[str, Any]:
    """给 doctor 用：当前生图选型与配置档状态（不含任何密钥内容）。"""
    app = cfg.app.get("app") or {}
    name = str(app.get("image_profile", "") or "")
    profile = cfg.profiles.get(name) if name else None
    return {"provider": provider_kind(cfg), "profile": name,
            "base_url": profile.base_url if profile else "",
            "model": profile.default_model if profile else "",
            "key_configured": bool(profile and profile.key_configured)}
