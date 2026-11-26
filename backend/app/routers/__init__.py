"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import batch_reparse, resource

# 批量重解析专用路由含固定前缀，先注册；资源动态路由 /api/{module} 放最后。
ROUTERS = [batch_reparse, resource]
