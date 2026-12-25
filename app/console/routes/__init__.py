# -*- coding: utf-8 -*-
"""控制台路由子包（按业务域拆分：auth / guarantee / transfer）。"""
from . import auth_routes, guarantee_routes, transfer_routes

__all__ = ['auth_routes', 'guarantee_routes', 'transfer_routes']
