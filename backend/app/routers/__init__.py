"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import coverage, cross_module, resource

# coverage 必须先注册：它占用 /api/coverage/* 固定路径，
# 否则会被 resource 的 /api/{module}/{entry_id} 动态路径抢先匹配。
ROUTERS = [coverage, resource, cross_module]
