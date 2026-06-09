"""驿递通 — 快递站点智能客服助手

FastAPI 主入口
"""
import os
import json
import logging
from typing import Optional
from pathlib import Path

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from logistics.client import JTApiClient, AuthConfig, JTApiError, explain_error
from logistics.parser import (
    parse, format_intercept_response, format_modify_response,
    format_callback_notification, OperationType,
)
from logistics.db import db, config_store
from logistics.feishu_bot import FeishuBot
from logistics.models import CallbackPayload

# ── 配置日志 ──
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("驿递通")

# ── 应用 ──
app = FastAPI(
    title="驿递通",
    description="快递站点智能客服助手 — 自动化处理快递拦截和修改地址",
    version="1.1.0",
)

# ── 全局组件（延迟初始化） ──
jt_client: Optional[JTApiClient] = None
feishu_bot: Optional[FeishuBot] = None

# 飞书事件验证 token（仅从 .env 读取，不与用户配置混用）
FEISHU_VERIFICATION_TOKEN = os.environ.get("FEISHU_VERIFICATION_TOKEN", "")

# ── 静态文件 ──
STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _get_logistics_config() -> dict:
    """获取物流配置：优先 DB，其次 .env 回退"""
    db_cfg = config_store.get()
    if db_cfg:
        return db_cfg
    # 兼容旧版 .env
    return {
        "api_account": os.environ.get("JT_API_ACCOUNT", ""),
        "plain_password": os.environ.get("JT_PLAIN_PASSWORD", ""),
        "private_key": os.environ.get("JT_PRIVATE_KEY", ""),
        "customer_code": os.environ.get("JT_CUSTOMER_CODE", ""),
        "feishu_app_id": os.environ.get("FEISHU_APP_ID", ""),
        "feishu_app_secret": os.environ.get("FEISHU_APP_SECRET", ""),
        "feishu_chat_id": "",
    }


def _init_components():
    """延迟初始化所有组件"""
    global jt_client, feishu_bot
    if jt_client is None:
        cfg = _get_logistics_config()
        auth = AuthConfig.from_dict(cfg)
        if auth.is_valid():
            jt_client = JTApiClient(auth=auth, customer_code=cfg.get("customer_code", ""))
            logger.info("[驿递通] 极兔API客户端已初始化")
    if feishu_bot is None:
        cfg = _get_logistics_config()
        app_id = cfg.get("feishu_app_id", "")
        app_secret = cfg.get("feishu_app_secret", "")
        if app_id and app_secret:
            feishu_bot = FeishuBot(app_id=app_id, app_secret=app_secret)
            logger.info("[驿递通] 飞书机器人已初始化")


def _rebuild_components():
    """热更新组件（配置变更后调用）"""
    global jt_client, feishu_bot
    cfg = _get_logistics_config()
    auth = AuthConfig.from_dict(cfg)
    if auth.is_valid():
        jt_client = JTApiClient(auth=auth, customer_code=cfg.get("customer_code", ""))
        logger.info("[驿递通] 极兔API客户端已重新初始化")
    else:
        jt_client = None
        logger.warning("[驿递通] 极兔API凭证不完整，客户端未初始化")

    app_id = cfg.get("feishu_app_id", "")
    app_secret = cfg.get("feishu_app_secret", "")
    if app_id and app_secret:
        feishu_bot = FeishuBot(app_id=app_id, app_secret=app_secret)
        logger.info("[驿递通] 飞书机器人已重新初始化")
    else:
        feishu_bot = None


# ═══════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════

class LogisticsConfigModel(BaseModel):
    """物流配置"""
    api_account: str = ""
    plain_password: str = ""
    private_key: str = ""
    customer_code: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_chat_id: str = ""


class ParseRequest(BaseModel):
    """指令解析请求"""
    text: str


# ═══════════════════════════════════════════════════════════
# 配置管理 API
# ═══════════════════════════════════════════════════════════

def _mask(s: str) -> str:
    """脱敏显示"""
    if len(s) <= 4:
        return s[:1] + "***" if s else ""
    return s[:2] + "****" + s[-2:]


@app.get("/api/config")
async def get_config():
    """获取当前的物流配置（脱敏）"""
    cfg = _get_logistics_config()
    return LogisticsConfigModel(
        api_account=_mask(cfg.get("api_account", "")),
        plain_password=_mask(cfg.get("plain_password", "")),
        private_key=_mask(cfg.get("private_key", "")),
        customer_code=cfg.get("customer_code", ""),
        feishu_app_id=_mask(cfg.get("feishu_app_id", "")),
        feishu_app_secret=_mask(cfg.get("feishu_app_secret", "")),
        feishu_chat_id=cfg.get("feishu_chat_id", ""),
    )


@app.put("/api/config")
async def update_config(cfg: LogisticsConfigModel):
    """更新物流配置（合并保存）"""
    existing = config_store.get()
    new_cfg = {**existing}
    for key in ("api_account", "plain_password", "private_key",
                "customer_code", "feishu_app_id", "feishu_app_secret", "feishu_chat_id"):
        val = getattr(cfg, key, None)
        if val:
            new_cfg[key] = val
    config_store.put_all(new_cfg)

    # 热更新组件
    _rebuild_components()
    return {"success": True, "message": "配置已保存"}


@app.post("/api/test-jt")
async def test_jt_connection(cfg: LogisticsConfigModel):
    """测试极兔 API 连接"""
    auth = AuthConfig.from_dict({
        "api_account": cfg.api_account,
        "plain_password": cfg.plain_password,
        "private_key": cfg.private_key,
    })
    if not auth.is_valid():
        raise HTTPException(400, "极兔API凭证不完整，请填写 api_account / plain_password / private_key")

    try:
        client = JTApiClient(auth=auth, customer_code=cfg.customer_code)
        result = client.test_connection()
        return {"success": True, "message": "连接成功 ✅", "data": result}
    except JTApiError as e:
        error_msg = explain_error(e.code)
        return {"success": False, "message": f"连接失败: {error_msg} ({e.code})"}
    except Exception as e:
        return {"success": False, "message": f"连接异常: {str(e)}"}


@app.post("/api/test-feishu")
async def test_feishu_connection(cfg: LogisticsConfigModel):
    """测试飞书连接"""
    if not cfg.feishu_app_id or not cfg.feishu_app_secret:
        raise HTTPException(400, "请填写 App ID 和 App Secret")

    try:
        bot = FeishuBot(app_id=cfg.feishu_app_id, app_secret=cfg.feishu_app_secret)
        token = bot._get_token()
        msg = "飞书连接成功 ✅"
        if cfg.feishu_chat_id:
            msg += f"，群聊 chat_id: {cfg.feishu_chat_id}"
        return {"success": True, "message": msg}
    except Exception as e:
        return {"success": False, "message": f"连接失败: {str(e)}"}


# ═══════════════════════════════════════════════════════════
# 页面路由
# ═══════════════════════════════════════════════════════════

@app.get("/", response_class=HTMLResponse)
async def index():
    """配置管理页面"""
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return HTMLResponse(index_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>驿递通</h1><p>配置页面未找到，请部署 static/index.html</p>")


# ═══════════════════════════════════════════════════════════
# 健康检查
# ═══════════════════════════════════════════════════════════

@app.get("/health")
async def health():
    cfg = _get_logistics_config()
    auth = AuthConfig.from_dict(cfg)
    jt_configured = auth.is_valid()
    return {
        "status": "ok",
        "version": "1.1.0",
        "name": "驿递通",
        "jt_configured": jt_configured,
        "feishu_configured": bool(cfg.get("feishu_app_id") and cfg.get("feishu_app_secret")),
    }


# ═══════════════════════════════════════════════════════════
# API 端点（可被百应智星或其他系统调用）
# ═══════════════════════════════════════════════════════════

def _require_jt_client():
    """确保极兔客户端可用"""
    _init_components()
    if jt_client is None:
        raise HTTPException(400, "极兔API未配置，请先在配置页面填写凭证")


@app.post("/api/intercept")
async def api_intercept(mail_no: str, reason: str = "客户要求拦截退回",
                        chat_id: str = None):
    """API：拦截退回"""
    _require_jt_client()
    op_id = db.log_operation("intercept", mail_no=mail_no,
                             feishu_chat_id=chat_id,
                             request_params={"reason": reason})
    try:
        data = jt_client.intercept(mail_no=mail_no, reason=reason)
        db.update_result(op_id, "submitted", response_data=data)
        return {
            "success": True, "op_id": op_id,
            "message": "拦截已提交", "data": data,
        }
    except JTApiError as e:
        error_msg = explain_error(e.code)
        db.update_result(op_id, "failed", error_message=f"{e.code}: {e.message}")
        return {"success": False, "op_id": op_id, "error": error_msg, "code": e.code}


@app.post("/api/modify-address")
async def api_modify_address(
    txlogistic_id: str, receiver_name: str, receiver_mobile: str,
    receiver_province: str = "", receiver_city: str = "",
    receiver_area: str = "", receiver_address: str = "",
    chat_id: str = None,
):
    """API：修改地址"""
    _require_jt_client()
    op_id = db.log_operation("modify_address", txlogistic_id=txlogistic_id,
                             feishu_chat_id=chat_id,
                             request_params={
                                 "receiver_name": receiver_name,
                                 "receiver_mobile": receiver_mobile,
                                 "receiver_address": receiver_address,
                             })
    try:
        data = jt_client.modify_address(
            txlogistic_id=txlogistic_id,
            receiver_name=receiver_name,
            receiver_mobile=receiver_mobile,
            receiver_province=receiver_province or "广东省",
            receiver_city=receiver_city or "深圳市",
            receiver_area=receiver_area or "南山区",
            receiver_address=receiver_address,
        )
        sorting_code = data.get("sortingCode", "")
        db.update_result(op_id, "completed", response_data=data)
        return {
            "success": True, "op_id": op_id,
            "message": "地址修改成功",
            "data": {"sorting_code": sorting_code, **data},
        }
    except JTApiError as e:
        error_msg = explain_error(e.code)
        db.update_result(op_id, "failed", error_message=f"{e.code}: {e.message}")
        return {"success": False, "op_id": op_id, "error": error_msg, "code": e.code}


@app.get("/api/operations")
async def list_operations(limit: int = 20):
    """查询操作记录"""
    return {"operations": db.get_recent(limit=limit)}


@app.get("/api/operations/{mail_no}")
async def get_operation(mail_no: str):
    """按运单号查询操作记录"""
    return {"operations": db.get_by_mail_no(mail_no)}


@app.post("/api/parse")
async def parse_command(req: ParseRequest):
    """解析飞书指令文本"""
    cmd = parse(req.text)
    return {
        "operation": cmd.operation.value,
        "mail_no": cmd.mail_no,
        "txlogistic_id": cmd.txlogistic_id,
        "receiver_name": cmd.receiver_name,
        "receiver_mobile": cmd.receiver_mobile,
        "receiver_address": cmd.receiver_address,
        "is_valid": cmd.is_valid,
        "confidence": cmd.confidence,
    }


# ═══════════════════════════════════════════════════════════
# 极兔拦截回传回调
# ═══════════════════════════════════════════════════════════

@app.post("/callback/intercept-feedback")
async def intercept_feedback(payload: CallbackPayload):
    """接收极兔拦截回传"""
    logger.info(f"[回传] 收到拦截回执: {payload}")

    mail_no = payload.mailNo or payload.billCode
    result = payload.interceptResult
    return_mail_no = payload.returnMailNo

    # 记录到数据库
    db.record_callback(mail_no, result or "unknown",
                       return_mail_no=return_mail_no)

    # 通知飞书群
    if feishu_bot:
        ops = db.get_by_mail_no(mail_no)
        if ops:
            chat_id = ops[0].get("feishu_chat_id")
            if chat_id:
                msg = format_callback_notification(
                    mail_no, result or "fail",
                    return_mail_no=return_mail_no
                )
                feishu_bot.send_group_message(chat_id, msg)

    return {"code": "1", "msg": "success"}


# ═══════════════════════════════════════════════════════════
# 飞书事件回调（接收群消息）
# ═══════════════════════════════════════════════════════════

@app.post("/feishu/event")
async def feishu_event(request: Request):
    """接收飞书事件回调"""
    body = await request.json()
    logger.info(f"[飞书] 收到事件: type={body.get('type', '')}")

    # 飞书 URL 验证 — 返回 challenge
    if body.get("type") == "url_verification" or body.get("challenge"):
        return PlainTextResponse(body.get("challenge", ""), status_code=200)

    # 事件验证
    if not FeishuBot.verify_event(body, FEISHU_VERIFICATION_TOKEN):
        logger.warning("[飞书] 事件签名验证失败")
        return JSONResponse({"code": 403, "msg": "invalid token"}, status_code=403)

    # 处理消息事件
    event_type = body.get("header", {}).get("event_type", "") if "header" in body else body.get("event", {}).get("type", "")
    if event_type != "im.message.receive_v1":
        return {"code": 0}

    event = body.get("event", {})
    message = event.get("message", {})
    chat_id = event.get("chat_id", "") or message.get("chat_id", "")
    sender = event.get("sender", {})

    if message.get("msg_type") != "text":
        return {"code": 0}

    content = message.get("content", "{}")
    try:
        content_obj = json.loads(content) if isinstance(content, str) else content
    except json.JSONDecodeError:
        content_obj = {}
    text = content_obj.get("text", "")

    if not text:
        return {"code": 0}

    logger.info(f"[飞书] 收到消息: {text[:100]}... 来自群 {chat_id}")

    # 确保组件已初始化
    _init_components()

    cmd = parse(text)

    if not cmd.is_valid:
        if feishu_bot:
            feishu_bot.send_group_message(chat_id,
                "📦 您好，我是驿递通！\n"
                "请发送以下指令：\n"
                "  @驿递通 拦截退回 {运单号}\n"
                "  @驿递通 修改地址 {运单号} 收件人:xxx 电话:xxx 地址:xxx\n"
                "  ────────\n"
                "  ⚠️ 责任声明：您发起操作即代表收件人本人同意。")
        return {"code": 0}

    # 确保极兔客户端可用
    if jt_client is None:
        if feishu_bot:
            feishu_bot.send_group_message(chat_id,
                "❌ 系统未配置极兔API凭证，请联系管理员在配置页面设置")
        return {"code": 0}

    # 执行操作
    try:
        if cmd.operation == OperationType.INTERCEPT:
            op_id = db.log_operation(
                "intercept", mail_no=cmd.mail_no,
                feishu_chat_id=chat_id,
                operator_name=sender.get("sender_id", {}).get("open_id", ""),
                request_params={"mail_no": cmd.mail_no},
            )
            data = jt_client.intercept(mail_no=cmd.mail_no)
            db.update_result(op_id, "submitted", response_data=data)
            if feishu_bot:
                msg = format_intercept_response(cmd.mail_no, True)
                feishu_bot.send_group_message(chat_id, msg)

        elif cmd.operation == OperationType.MODIFY_ADDRESS:
            if not cmd.receiver_name or not cmd.receiver_mobile:
                if feishu_bot:
                    feishu_bot.send_group_message(chat_id,
                        "❌ 信息不全，请提供：\n"
                        f"  @驿递通 修改地址 {cmd.mail_no or cmd.txlogistic_id} "
                        f"收件人:xxx 电话:xxx 地址:xxx")
                return {"code": 0}

            op_id = db.log_operation(
                "modify_address", txlogistic_id=cmd.txlogistic_id or cmd.mail_no,
                feishu_chat_id=chat_id,
                operator_name=sender.get("sender_id", {}).get("open_id", ""),
                request_params={
                    "name": cmd.receiver_name,
                    "mobile": cmd.receiver_mobile,
                    "address": cmd.receiver_address,
                },
            )
            data = jt_client.modify_address(
                txlogistic_id=cmd.txlogistic_id or cmd.mail_no,
                receiver_name=cmd.receiver_name,
                receiver_mobile=cmd.receiver_mobile,
                receiver_province=cmd.receiver_province or "",
                receiver_city=cmd.receiver_city or "",
                receiver_area=cmd.receiver_area or "",
                receiver_address=cmd.receiver_address or "默认地址",
            )
            db.update_result(op_id, "completed", response_data=data)
            if feishu_bot:
                sorting_code = data.get("sortingCode", "")
                msg = format_modify_response(
                    cmd.txlogistic_id or cmd.mail_no, True,
                    new_address=cmd.receiver_address,
                    sorting_code=sorting_code,
                )
                feishu_bot.send_group_message(chat_id, msg)

    except JTApiError as e:
        error_msg = explain_error(e.code)
        logger.error(f"[执行] 极兔API错误: {e.code}: {e.message}")
        if feishu_bot:
            error_text = f"❌ 操作失败\n  原因：{error_msg}\n  ────────\n  💡 建议联系极兔客服处理"
            feishu_bot.send_group_message(chat_id, error_text)
    except Exception as e:
        logger.exception(f"[执行] 未预期错误: {e}")
        if feishu_bot:
            feishu_bot.send_group_message(chat_id,
                f"❌ 系统错误，请稍后重试\n  错误：{str(e)[:100]}")

    return {"code": 0}


# ═══════════════════════════════════════════════════════════
# 启动事件
# ═══════════════════════════════════════════════════════════

@app.on_event("startup")
async def startup():
    logger.info("=" * 50)
    logger.info("  驿递通 v1.1.0 启动")
    logger.info("  快递站点智能客服助手")
    logger.info("  配置页面: http://localhost:8085/")
    logger.info("=" * 50)
    _init_components()


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8085))
    host = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run(app, host=host, port=port)
