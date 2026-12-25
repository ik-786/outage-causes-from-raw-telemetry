"""Eight companies and what happens in their systems when a user clicks.

Every domain lists its services, databases, caches and external partners with their operations, and the endpoints with
requests per second and objective. The times are only relative: build() places the instances on hosts and scales CPU
times and disks so that everything is about as busy as in a healthy system, all depending on a seed, so that no two
systems are alike.
"""

from __future__ import annotations

import random
from dataclasses import replace

from system import Begin, Cached, Call, Commit, Cpu, Lock, Read, Service, System, Wait


def app(n: int, workers: int, ops: dict, **more) -> tuple:
    return "service", n, dict(workers=workers, ops=ops, **more)


def db(statements: dict, cores: int = 4, **more) -> tuple:
    return "database", 1, dict(workers=400, queue=5000, ops={"commit": [Cpu(0.15), Read(1)], **statements}, cores=cores, **more)


def cache(capacity: int) -> tuple:
    return "cache", 1, dict(workers=1, queue=20000, capacity=capacity, ops={"get": [Cpu(0.03, 4)], "set": [Cpu(0.04, 4)]})


def partner(**ops) -> tuple:
    return "external", 1, dict(workers=100000, ops={name: [Wait(base, ms)] for name, (base, ms) in ops.items()})


JAVA = dict(heap=1200.0, live=330.0, alloc=6.0)


def shop():
    services = {
        "gateway": app(2, 4000, {
            "home": [Cpu(0.6), Call("web", "home", timeout=5)],
            "product": [Cpu(0.5), Call("web", "product", timeout=5)],
            "search": [Cpu(0.5), Call("search", "query", timeout=4)],
            "cart": [Cpu(0.5), Call("cart", "add", timeout=5)],
            "checkout": [Cpu(0.8), Call("checkout", "place", timeout=10)],
            "orders": [Cpu(0.5), Call("orders", "history", timeout=5)]}),
        "web": app(4, 40, {
            "home": [Cpu(6), Cached("redis", "pages", "catalog-db", "select page", 3), Call("recommendations", "top", timeout=0.4, optional=True), Cpu(5)],
            "product": [Cpu(4), Call("catalog", "product", timeout=2, retries=1, group=1), Call("pricing", "quote", timeout=1.5, retries=1, group=1),
                        Call("recommendations", "similar", timeout=0.4, optional=True, group=1), Cpu(6)]}),
        "search": app(3, 30, {"query": [Cpu(18, 3), Call("catalog", "list", timeout=2, retries=1), Cpu(3)]}),
        "catalog": app(3, 40, {
            "product": [Cpu(2.5), Cached("redis", "products", "catalog-db", "select product", timeout=1.5, retries=1), Cpu(1.5)],
            "list": [Cpu(3), Cached("redis", "products", "catalog-db", "select product", 8, timeout=1.5, retries=1), Cpu(2)]}, **JAVA),
        "pricing": app(3, 24, {"quote": [Cpu(9, 3)]}),
        "recommendations": app(2, 24, {"top": [Cpu(14, 3)], "similar": [Cpu(11, 3)]}),
        "cart": app(2, 32, {
            "add": [Cpu(3), Call("pricing", "quote", timeout=1.5, retries=1), Call("inventory", "check", timeout=1.5, retries=1),
                    Call("orders-db", "upsert cart", timeout=2), Cpu(1)],
            "read": [Cpu(2), Call("orders-db", "select cart", 2, timeout=2), Cpu(1)]}),
        "checkout": app(3, 40, {"place": [
            Cpu(5), Call("cart", "read", timeout=2, retries=1), Call("pricing", "quote", 2, timeout=1.5, retries=1), Call("inventory", "reserve", timeout=2),
            Call("payments", "charge", timeout=6), Call("orders", "create", timeout=3), Cpu(3)]}),
        "inventory": app(2, 32, {
            "check": [Cpu(1.5), Call("orders-db", "select stock", timeout=1.5, retries=1), Cpu(1)],
            "reserve": [Cpu(2), Begin("orders-db"), Call("orders-db", "update stock", timeout=2), Cpu(2), Commit("orders-db"), Cpu(1)]}),
        "payments": app(2, 32, {"charge": [Cpu(4), Call("card-processor", "authorize", timeout=5), Call("orders-db", "insert payment", timeout=2), Cpu(2)]}),
        "orders": app(2, 32, {
            "create": [Cpu(4), Begin("orders-db"), Call("orders-db", "insert order", timeout=2), Call("orders-db", "insert item", 3, timeout=2), Commit("orders-db"), Cpu(2)],
            "history": [Cpu(3), Call("orders-db", "select orders", timeout=2, retries=1), Call("orders-db", "select items", 5, timeout=2, retries=1), Cpu(4)]}, **JAVA),
        "catalog-db": db({"select product": [Cpu(0.9), Read(0.8)], "select page": [Cpu(1.6), Read(2)]}, channels=2, disk_ms=0.5),
        "orders-db": db({"select stock": [Cpu(0.4), Read(0.1)], "update stock": [Lock("stock", 0.04), Cpu(0.6), Read(0.5)], "insert payment": [Cpu(0.4), Read(1)],
                         "insert order": [Cpu(0.5), Read(1)], "insert item": [Cpu(0.3), Read(0.3)], "select orders": [Cpu(1.2), Read(1.5)],
                         "select items": [Cpu(0.5), Read(0.5)], "select cart": [Cpu(0.4), Read(0.1)], "upsert cart": [Lock("carts"), Cpu(0.5), Read(1)]}),
        "redis": cache(9000),
        "card-processor": partner(authorize=(180, 120)),
    }
    return dict(services=services, tables={("orders-db", "stock"): 12, ("orders-db", "carts"): 1},
                spaces={("redis", "products"): (60000, 1.05, 900.0), ("redis", "pages"): (400, 0.8, 120.0)},
                endpoints={"GET /": ("gateway", "home", 34, 0.8), "GET /product": ("gateway", "product", 42, 0.8), "GET /search": ("gateway", "search", 18, 1.0),
                           "POST /cart": ("gateway", "cart", 14, 0.8), "POST /checkout": ("gateway", "checkout", 6, 2.5), "GET /orders": ("gateway", "orders", 5, 1.0)})


def rides():
    services = {
        "gateway": app(2, 4000, {
            "eta": [Cpu(0.4), Call("rider-api", "eta", timeout=3)],
            "request": [Cpu(0.6), Call("rider-api", "request", timeout=8)],
            "position": [Cpu(0.3), Call("tracking", "update", timeout=2)],
            "trip": [Cpu(0.4), Call("rider-api", "trip", timeout=4)],
            "receipt": [Cpu(0.4), Call("billing", "receipt", timeout=4)]}),
        "rider-api": app(4, 40, {
            "eta": [Cpu(3), Call("maps", "route", timeout=1.5, retries=1, group=1), Call("surge", "factor", timeout=1, optional=True, group=1), Cpu(2)],
            "request": [Cpu(4), Call("accounts", "check", timeout=2, retries=1), Call("dispatch", "match", timeout=5), Call("trips", "open", timeout=3), Cpu(3)],
            "trip": [Cpu(2), Call("trips", "read", timeout=2, retries=1), Call("tracking", "last", timeout=1, optional=True), Cpu(2)]}),
        "tracking": app(3, 32, {
            "update": [Cpu(1.6), Call("geo-cache", "set", timeout=0.5, optional=True), Cpu(0.6)],
            "last": [Cpu(1), Cached("geo-cache", "drivers", "trips-db", "select position"), Cpu(0.5)],
            "near": [Cpu(3), Cached("geo-cache", "drivers", "trips-db", "select position", 12), Cpu(2)]}),
        "dispatch": app(3, 40, {"match": [
            Cpu(9, 3), Call("tracking", "near", timeout=2, retries=1), Call("maps", "route", 5, timeout=1.5, retries=1), Call("surge", "factor", timeout=1, optional=True), Cpu(6)]}, **JAVA),
        "maps": app(5, 24, {"route": [Cpu(13, 3), Cached("tiles-cache", "tiles", "maps-db", "select tile", 4), Cpu(2)]}),
        "surge": app(2, 24, {"factor": [Cpu(4), Call("trips-db", "count open", timeout=1), Cpu(1)]}),
        "accounts": app(2, 32, {"check": [Cpu(3), Call("accounts-db", "select rider", timeout=1.5, retries=1), Call("accounts-db", "select card", timeout=1.5, retries=1), Cpu(1)]}),
        "trips": app(2, 32, {
            "open": [Cpu(3), Begin("trips-db"), Call("trips-db", "insert trip", timeout=2), Call("trips-db", "update driver", timeout=2), Commit("trips-db"),
                     Call("push", "send", timeout=2, optional=True), Cpu(2)],
            "read": [Cpu(2), Call("trips-db", "select trip", timeout=2, retries=1), Cpu(1)]}),
        "billing": app(2, 24, {"receipt": [Cpu(6), Call("accounts-db", "select charges", 2, timeout=2, retries=1), Call("trips", "read", timeout=2), Cpu(5)]}, **JAVA),
        "trips-db": db({"select position": [Cpu(0.4), Read(0.4)], "count open": [Cpu(1.2)], "insert trip": [Cpu(0.6), Read(1)], "update driver": [Lock("drivers", 0.05), Cpu(0.5), Read(0.6)],
                        "select trip": [Cpu(0.5), Read(0.6)]}),
        "accounts-db": db({"select rider": [Cpu(0.4), Read(0.4)], "select card": [Cpu(0.4), Read(0.3)], "select charges": [Cpu(1.1), Read(3)]}, cores=2, channels=2),
        "maps-db": db({"select tile": [Cpu(1.3), Read(2.5)]}, channels=3, disk_ms=0.6),
        "geo-cache": cache(30000), "tiles-cache": cache(14000),
        "push": partner(send=(40, 50)),
    }
    return dict(services=services, tables={("trips-db", "drivers"): 8},
                spaces={("geo-cache", "drivers"): (22000, 0.4, 0.0), ("tiles-cache", "tiles"): (90000, 1.1, 0.0)},
                endpoints={"GET /eta": ("gateway", "eta", 45, 0.8), "POST /ride": ("gateway", "request", 7, 2.0), "POST /position": ("gateway", "position", 160, 0.3),
                           "GET /trip": ("gateway", "trip", 30, 0.6), "GET /receipt": ("gateway", "receipt", 4, 1.0)})


def video():
    services = {
        "gateway": app(2, 4000, {
            "browse": [Cpu(0.6), Call("tv-api", "browse", timeout=5)],
            "play": [Cpu(0.5), Call("playback", "start", timeout=6)],
            "progress": [Cpu(0.3), Call("history", "save", timeout=3)],
            "profile": [Cpu(0.4), Call("tv-api", "profile", timeout=4)]}),
        "tv-api": app(4, 48, {
            "browse": [Cpu(5), Call("profiles", "read", timeout=1.5, retries=1), Call("rows", "build", timeout=3, retries=1), Cpu(8)],
            "profile": [Cpu(3), Call("profiles", "read", timeout=1.5, retries=1), Call("history", "recent", timeout=2, optional=True), Cpu(3)]}),
        "rows": app(4, 32, {"build": [Cpu(6), Call("titles", "read", 14, timeout=1, retries=1), Call("ranking", "score", timeout=1, optional=True), Cpu(5)]}, **JAVA),
        "titles": app(3, 40, {"read": [Cpu(0.9), Cached("title-cache", "titles", "titles-db", "select title", timeout=1), Cpu(0.4)]}),
        "ranking": app(3, 24, {"score": [Cpu(22, 3)]}),
        "profiles": app(2, 32, {"read": [Cpu(1.5), Cached("session-cache", "profiles", "accounts-db", "select profile", timeout=1.5, retries=1), Cpu(0.8)]}),
        "playback": app(3, 40, {"start": [
            Cpu(5), Call("profiles", "read", timeout=1.5, retries=1), Call("titles", "read", 2, timeout=1, retries=1), Call("licenses", "grant", timeout=4), Call("cdn", "token", timeout=2), Cpu(4)]}),
        "licenses": app(2, 24, {"grant": [Cpu(3), Begin("accounts-db"), Call("accounts-db", "update devices", timeout=2), Call("drm-vendor", "issue", timeout=3), Commit("accounts-db"), Cpu(2)]}),
        "history": app(2, 40, {
            "save": [Cpu(1.4), Call("history-db", "upsert position", timeout=2), Cpu(0.4)],
            "recent": [Cpu(1.6), Call("history-db", "select recent", timeout=1.5), Cpu(1)]}),
        "titles-db": db({"select title": [Cpu(0.8), Read(1.2)]}, channels=2, disk_ms=0.5),
        "accounts-db": db({"select profile": [Cpu(0.5), Read(0.3)], "update devices": [Lock("devices", 0.03), Cpu(0.6), Read(0.5)]}, cores=2),
        "history-db": db({"upsert position": [Lock("positions"), Cpu(0.7), Read(1.2)], "select recent": [Cpu(1.4), Read(2.5)]}),
        "title-cache": cache(8000), "session-cache": cache(40000),
        "drm-vendor": partner(issue=(60, 60)), "cdn": partner(token=(15, 15)),
    }
    return dict(services=services, tables={("accounts-db", "devices"): 10, ("history-db", "positions"): 1},
                spaces={("title-cache", "titles"): (25000, 0.95, 1800.0), ("session-cache", "profiles"): (90000, 0.9, 0.0)},
                endpoints={"GET /browse": ("gateway", "browse", 30, 1.0), "POST /play": ("gateway", "play", 14, 1.2), "POST /progress": ("gateway", "progress", 90, 0.4),
                           "GET /profile": ("gateway", "profile", 16, 0.8)})


def bank():
    services = {
        "gateway": app(2, 4000, {
            "login": [Cpu(0.6), Call("auth", "login", timeout=5)],
            "balance": [Cpu(0.4), Call("mobile-api", "overview", timeout=4)],
            "transfer": [Cpu(0.7), Call("mobile-api", "transfer", timeout=10)],
            "statement": [Cpu(0.5), Call("statements", "render", timeout=8)]}),
        "mobile-api": app(3, 40, {
            "overview": [Cpu(4), Call("auth", "verify", timeout=1.5, retries=1), Call("accounts", "list", timeout=2, retries=1), Call("offers", "best", timeout=0.5, optional=True), Cpu(4)],
            "transfer": [Cpu(5), Call("auth", "verify", timeout=1.5, retries=1), Call("limits", "check", timeout=2, retries=1), Call("fraud", "score", timeout=3), Call("ledger", "post", timeout=5), Cpu(3)]}),
        "auth": app(3, 32, {
            "login": [Cpu(24, 4), Call("auth-db", "select user", timeout=1.5, retries=1), Call("sms", "send", p=0.15, timeout=3), Call("auth-db", "insert session", timeout=2), Cpu(2)],
            "verify": [Cpu(1.8), Cached("session-cache", "sessions", "auth-db", "select session", timeout=1.5, retries=1), Cpu(0.5)]}),
        "accounts": app(3, 32, {"list": [Cpu(3), Call("ledger-db", "select accounts", timeout=2, retries=1), Call("ledger-db", "sum entries", 2.5, timeout=2, retries=1), Cpu(2)]}, **JAVA),
        "offers": app(2, 16, {"best": [Cpu(16, 3)]}),
        "limits": app(2, 24, {"check": [Cpu(2), Call("ledger-db", "sum day", timeout=2, retries=1), Cpu(1)]}),
        "fraud": app(3, 24, {"score": [Cpu(20, 3), Call("sanctions", "screen", timeout=2.5), Call("ledger-db", "select recent", 3, timeout=2), Cpu(8)]}, **JAVA),
        "ledger": app(3, 40, {"post": [Cpu(4), Begin("ledger-db"), Call("ledger-db", "lock account", timeout=2), Call("ledger-db", "insert entry", 2, timeout=2), Cpu(1.5), Commit("ledger-db"), Cpu(2)]}),
        "statements": app(2, 16, {"render": [Cpu(12, 3), Call("ledger-db", "select month", timeout=5), Cpu(30, 4)]}),
        "ledger-db": db({"select accounts": [Cpu(0.6), Read(0.4)], "sum entries": [Cpu(1.8), Read(1.2)], "sum day": [Cpu(1.2), Read(0.6)], "select recent": [Cpu(0.7), Read(0.8)],
                         "lock account": [Lock("accounts", 0.05), Cpu(0.4)], "insert entry": [Cpu(0.4), Read(1)], "select month": [Cpu(9), Read(20)]}, cores=8),
        "auth-db": db({"select user": [Cpu(0.5), Read(0.4)], "insert session": [Cpu(0.4), Read(1)], "select session": [Cpu(0.4), Read(0.3)]}, cores=2),
        "session-cache": cache(60000),
        "sms": partner(send=(120, 150)), "sanctions": partner(screen=(70, 60)),
    }
    return dict(services=services, tables={("ledger-db", "accounts"): 6},
                spaces={("session-cache", "sessions"): (70000, 0.7, 2400.0)},
                endpoints={"POST /login": ("gateway", "login", 9, 1.5), "GET /balance": ("gateway", "balance", 48, 0.8), "POST /transfer": ("gateway", "transfer", 12, 2.0),
                           "GET /statement": ("gateway", "statement", 2.5, 2.5)})


def travel():
    services = {
        "gateway": app(2, 4000, {
            "flights": [Cpu(0.6), Call("flight-search", "search", timeout=8)],
            "hotels": [Cpu(0.5), Call("hotel-search", "search", timeout=6)],
            "hotel": [Cpu(0.4), Call("hotels", "read", timeout=3)],
            "book": [Cpu(0.7), Call("booking", "book", timeout=12)],
            "trips": [Cpu(0.4), Call("booking", "list", timeout=4)]}),
        "flight-search": app(4, 40, {"search": [Cpu(12, 3), Call("fares", "quote", 3, timeout=3, retries=1, group=1), Call("airlines", "seats", 2, timeout=3, group=1), Cpu(14, 3)]}),
        "fares": app(4, 32, {"quote": [Cpu(7), Cached("fare-cache", "fares", "fares-db", "select fares", 5, timeout=2, retries=1), Cpu(4)]}, **JAVA),
        "hotel-search": app(3, 32, {"search": [Cpu(9, 3), Call("hotels", "read", 8, timeout=1.5, retries=1), Call("reviews", "summary", timeout=0.8, optional=True), Cpu(5)]}),
        "hotels": app(3, 40, {"read": [Cpu(1.8), Cached("hotel-cache", "hotels", "hotels-db", "select hotel", timeout=1.5), Call("currency", "convert", timeout=1, optional=True), Cpu(0.8)]}),
        "reviews": app(2, 24, {"summary": [Cpu(5), Call("hotels-db", "select reviews", 2, timeout=1.5), Cpu(4)]}),
        "currency": app(2, 24, {"convert": [Cpu(1)]}),
        "booking": app(3, 32, {
            "book": [Cpu(6), Call("customers", "read", timeout=2, retries=1), Begin("booking-db"), Call("booking-db", "reserve seat", timeout=3), Call("airlines", "hold", timeout=4),
                     Call("booking-db", "insert booking", timeout=3), Commit("booking-db"), Call("cards", "charge", timeout=5), Cpu(4)],
            "list": [Cpu(3), Call("booking-db", "select trips", timeout=2, retries=1), Call("booking-db", "select legs", 4, timeout=2, retries=1), Cpu(2)]}, **JAVA),
        "customers": app(2, 24, {"read": [Cpu(2), Call("booking-db", "select customer", timeout=2, retries=1), Cpu(1)]}),
        "fares-db": db({"select fares": [Cpu(1.4), Read(2.2)]}, channels=3, disk_ms=0.5),
        "hotels-db": db({"select hotel": [Cpu(0.7), Read(0.8)], "select reviews": [Cpu(1.6), Read(3)]}),
        "booking-db": db({"reserve seat": [Lock("seats", 0.06), Cpu(0.6), Read(0.5)], "insert booking": [Cpu(0.6), Read(1)], "select trips": [Cpu(0.8), Read(1)],
                          "select legs": [Cpu(0.4), Read(0.4)], "select customer": [Cpu(0.4), Read(0.3)]}, cores=2),
        "fare-cache": cache(30000), "hotel-cache": cache(12000),
        "airlines": partner(seats=(110, 90), hold=(90, 80)), "cards": partner(charge=(200, 120)),
    }
    return dict(services=services, tables={("booking-db", "seats"): 10},
                spaces={("fare-cache", "fares"): (120000, 1.0, 600.0), ("hotel-cache", "hotels"): (30000, 1.0, 1800.0)},
                endpoints={"GET /flights": ("gateway", "flights", 20, 1.5), "GET /hotels": ("gateway", "hotels", 22, 1.0), "GET /hotel": ("gateway", "hotel", 40, 0.5),
                           "POST /booking": ("gateway", "book", 4, 3.0), "GET /trips": ("gateway", "trips", 10, 0.8)})


def food():
    services = {
        "gateway": app(2, 4000, {
            "feed": [Cpu(0.6), Call("app-api", "feed", timeout=5)],
            "menu": [Cpu(0.4), Call("app-api", "menu", timeout=4)],
            "order": [Cpu(0.7), Call("ordering", "submit", timeout=10)],
            "track": [Cpu(0.3), Call("couriers", "track", timeout=2)],
            "kitchen": [Cpu(0.3), Call("kitchens", "poll", timeout=3)]}),
        "app-api": app(4, 40, {
            "feed": [Cpu(5), Call("restaurants", "near", timeout=2, retries=1), Call("ratings", "many", timeout=0.6, optional=True), Call("promotions", "active", timeout=1, retries=1), Cpu(6)],
            "menu": [Cpu(3), Call("menus", "read", timeout=2, retries=1), Call("promotions", "active", timeout=1, retries=1), Cpu(3)]}),
        "restaurants": app(3, 32, {
            "near": [Cpu(11, 3), Cached("places-cache", "places", "places-db", "select place", 10, timeout=1.5), Cpu(4)],
            "read": [Cpu(1.5), Cached("places-cache", "places", "places-db", "select place", timeout=1.5), Cpu(0.5)]}, **JAVA),
        "menus": app(3, 32, {"read": [Cpu(4), Cached("menu-cache", "menus", "places-db", "select menu", timeout=2, retries=1), Cpu(3)]}),
        "ratings": app(2, 24, {"many": [Cpu(9, 3), Call("places-db", "select ratings", timeout=1.5), Cpu(2)]}),
        "promotions": app(2, 24, {"active": [Cpu(3.5), Cached("menu-cache", "promos", "orders-db", "select promos", timeout=1), Cpu(1)]}),
        "ordering": app(3, 40, {"submit": [
            Cpu(5), Call("restaurants", "read", timeout=1.5, retries=1), Call("promotions", "active", timeout=1, retries=1), Call("wallet", "charge", timeout=6),
            Begin("orders-db"), Call("orders-db", "insert order", timeout=2), Call("orders-db", "insert dish", 4, timeout=2), Commit("orders-db"), Call("couriers", "assign", timeout=4), Cpu(3)]}),
        "wallet": app(2, 24, {"charge": [Cpu(4), Call("bank-gateway", "pay", timeout=5), Call("orders-db", "insert payment", timeout=2), Cpu(2)]}),
        "couriers": app(3, 32, {
            "track": [Cpu(1.5), Call("orders-db", "select position", timeout=1), Cpu(0.5)],
            "assign": [Cpu(12, 3), Call("orders-db", "update courier", timeout=3), Cpu(2)]}),
        "kitchens": app(2, 32, {"poll": [Cpu(2), Call("orders-db", "select open", timeout=2, retries=1), Cpu(1)]}),
        "places-db": db({"select place": [Cpu(0.6), Read(0.9)], "select menu": [Cpu(2), Read(3)], "select ratings": [Cpu(1.8), Read(2)]}, channels=2, disk_ms=0.5),
        "orders-db": db({"insert order": [Cpu(0.5), Read(1)], "insert dish": [Cpu(0.3), Read(0.3)], "insert payment": [Cpu(0.4), Read(1)], "select position": [Cpu(0.5), Read(0.2)],
                         "update courier": [Lock("couriers", 0.05), Cpu(0.6), Read(0.6)], "select open": [Cpu(1.4), Read(0.5)], "select promos": [Cpu(1.2), Read(0.5)]}),
        "places-cache": cache(9000), "menu-cache": cache(7000),
        "bank-gateway": partner(pay=(150, 140)),
    }
    return dict(services=services, tables={("orders-db", "couriers"): 7},
                spaces={("places-cache", "places"): (24000, 0.95, 1200.0), ("menu-cache", "menus"): (14000, 0.9, 900.0), ("menu-cache", "promos"): (300, 0.9, 60.0)},
                endpoints={"GET /feed": ("gateway", "feed", 32, 1.0), "GET /menu": ("gateway", "menu", 38, 0.8), "POST /order": ("gateway", "order", 6, 2.5),
                           "GET /track": ("gateway", "track", 70, 0.4), "GET /kitchen": ("gateway", "kitchen", 40, 0.5)})


def tickets():
    services = {
        "gateway": app(2, 4000, {
            "event": [Cpu(0.4), Call("site", "event", timeout=4)],
            "seats": [Cpu(0.5), Call("seating", "map", timeout=4)],
            "hold": [Cpu(0.5), Call("seating", "hold", timeout=6)],
            "buy": [Cpu(0.7), Call("sales", "buy", timeout=10)],
            "scan": [Cpu(0.3), Call("entry", "scan", timeout=2)]}),
        "site": app(3, 40, {"event": [Cpu(4), Call("events", "read", timeout=1.5, retries=1), Call("artists", "read", timeout=0.8, optional=True), Call("price-list", "offer", timeout=1.5, retries=1), Cpu(5)]}),
        "events": app(3, 32, {"read": [Cpu(2), Cached("event-cache", "events", "events-db", "select event", 2, timeout=1.5, retries=1), Cpu(1)]}),
        "artists": app(2, 24, {"read": [Cpu(3), Cached("event-cache", "artists", "events-db", "select artist", timeout=1), Cpu(1)]}),
        "price-list": app(3, 24, {"offer": [Cpu(8, 3), Call("events-db", "select prices", timeout=1.5, retries=1), Cpu(2)]}, **JAVA),
        "seating": app(4, 40, {
            "map": [Cpu(7), Call("seats-db", "select section", 3, timeout=2, retries=1), Call("price-list", "offer", timeout=1.5, retries=1), Cpu(9, 3)],
            "hold": [Cpu(3), Begin("seats-db"), Call("seats-db", "lock seat", timeout=2.5), Call("seats-db", "insert hold", timeout=2), Commit("seats-db"), Cpu(1)]}, **JAVA),
        "sales": app(3, 32, {"buy": [Cpu(5), Call("seating", "hold", timeout=4), Call("fraud-check", "score", timeout=2, optional=True), Call("card-acquirer", "capture", timeout=6),
                                     Call("seats-db", "insert ticket", 2, timeout=2), Call("mailer", "queue", timeout=1, optional=True), Cpu(4)]}),
        "fraud-check": app(2, 16, {"score": [Cpu(28, 3)]}),
        "mailer": app(1, 16, {"queue": [Cpu(3), Call("mail-relay", "send", timeout=2, optional=True), Cpu(1)]}),
        "entry": app(2, 32, {"scan": [Cpu(1.8), Call("seats-db", "select ticket", timeout=1, retries=1), Cpu(0.6)]}),
        "events-db": db({"select event": [Cpu(0.7), Read(1)], "select artist": [Cpu(0.9), Read(1.5)], "select prices": [Cpu(0.6), Read(0.3)]}, cores=2, channels=2, disk_ms=0.5),
        "seats-db": db({"select section": [Cpu(1.1), Read(0.4)], "lock seat": [Lock("seats", 0.08), Cpu(0.4), Read(0.3)], "insert hold": [Cpu(0.4), Read(1)],
                        "insert ticket": [Cpu(0.4), Read(1)], "select ticket": [Cpu(0.3), Read(0.4)]}),
        "event-cache": cache(5000),
        "card-acquirer": partner(capture=(220, 160)), "mail-relay": partner(send=(60, 80)),
    }
    return dict(services=services, tables={("seats-db", "seats"): 9},
                spaces={("event-cache", "events"): (9000, 1.0, 600.0), ("event-cache", "artists"): (7000, 1.0, 1800.0)},
                endpoints={"GET /event": ("gateway", "event", 46, 0.8), "GET /seats": ("gateway", "seats", 26, 0.8), "POST /hold": ("gateway", "hold", 10, 1.0),
                           "POST /buy": ("gateway", "buy", 5, 2.5), "POST /scan": ("gateway", "scan", 60, 0.3)})


def social():
    services = {
        "gateway": app(2, 4000, {
            "timeline": [Cpu(0.5), Call("feed-api", "timeline", timeout=5)],
            "post": [Cpu(0.6), Call("posts", "create", timeout=6)],
            "like": [Cpu(0.3), Call("reactions", "add", timeout=2)],
            "profile": [Cpu(0.4), Call("feed-api", "profile", timeout=4)],
            "inbox": [Cpu(0.4), Call("messages", "inbox", timeout=4)]}),
        "feed-api": app(4, 48, {
            "timeline": [Cpu(5), Call("graph", "follows", timeout=1.5, retries=1), Call("posts", "read", 10, timeout=1.2, retries=1), Call("ads", "pick", timeout=0.4, optional=True), Cpu(7)],
            "profile": [Cpu(3), Call("users", "read", timeout=1.5, retries=1), Call("posts", "read", 5, timeout=1.2, retries=1), Cpu(3)]}),
        "graph": app(3, 32, {"follows": [Cpu(4), Cached("graph-cache", "follows", "graph-db", "select follows", timeout=1.5), Cpu(1.5)]}, **JAVA),
        "posts": app(4, 40, {
            "read": [Cpu(1.1), Cached("post-cache", "posts", "posts-db", "select post", timeout=1), Call("users", "read", p=0.3, timeout=1, retries=1), Cpu(0.6)],
            "create": [Cpu(5), Call("moderation", "check", timeout=3), Call("posts-db", "insert post", timeout=2), Call("graph", "follows", timeout=1.5, retries=1), Cpu(3)]}),
        "users": app(2, 32, {"read": [Cpu(1), Cached("graph-cache", "users", "graph-db", "select user", timeout=1, retries=1), Cpu(0.4)]}),
        "reactions": app(2, 32, {"add": [Cpu(1.4), Call("posts-db", "update likes", timeout=1.5), Cpu(0.4)]}),
        "messages": app(2, 32, {"inbox": [Cpu(3), Call("messages-db", "select threads", timeout=2, retries=1), Call("messages-db", "select last", 6, timeout=2, retries=1), Call("users", "read", 3, timeout=1, retries=1), Cpu(3)]}),
        "moderation": app(3, 16, {"check": [Cpu(45, 3), Call("image-scan", "scan", p=0.3, timeout=2.5)]}),
        "ads": app(3, 24, {"pick": [Cpu(16, 3)]}, **JAVA),
        "graph-db": db({"select follows": [Cpu(1.8), Read(2.5)], "select user": [Cpu(0.5), Read(0.6)]}, channels=2, disk_ms=0.5),
        "posts-db": db({"select post": [Cpu(0.7), Read(1.2)], "insert post": [Cpu(0.6), Read(1)], "update likes": [Lock("posts", 0.06), Cpu(0.5), Read(0.7)]}),
        "messages-db": db({"select threads": [Cpu(0.9), Read(1.2)], "select last": [Cpu(0.4), Read(0.5)]}, cores=2),
        "graph-cache": cache(26000), "post-cache": cache(20000),
        "image-scan": partner(scan=(140, 100)),
    }
    return dict(services=services, tables={("posts-db", "posts"): 8},
                spaces={("graph-cache", "follows"): (40000, 0.9, 1200.0), ("graph-cache", "users"): (60000, 0.95, 3600.0), ("post-cache", "posts"): (80000, 1.05, 0.0)},
                endpoints={"GET /timeline": ("gateway", "timeline", 34, 1.0), "POST /post": ("gateway", "post", 4, 1.5), "POST /like": ("gateway", "like", 45, 0.3),
                           "GET /profile": ("gateway", "profile", 18, 0.8), "GET /inbox": ("gateway", "inbox", 12, 0.8)})


DOMAINS = {f.__name__: f for f in (shop, rides, video, bank, travel, food, tickets, social)}


# ---- from a domain to a system ---------------------------------------------------------------------------------------------


def rates(domain: dict, misses: float = 0.12) -> dict[tuple[str, str], float]:
    """Expected calls per second of every operation, if everything works. `misses`: assumed share of cache misses."""
    services, rate = domain["services"], {}

    def add(service, op, r):
        rate[service, op] = rate.get((service, op), 0.0) + r
        for st in services[service][2]["ops"][op]:
            if isinstance(st, Call):
                add(st.to, st.op, r * st.n * st.p)
            elif isinstance(st, Cached):
                add(st.cache, "get", r * st.n * st.p)
                add(st.cache, "set", r * st.n * st.p * misses)
                add(st.to, st.op, r * st.n * st.p * misses)
            elif isinstance(st, Commit):
                add(st.db, "commit", r)

    for service, op, r, _ in domain["endpoints"].values():
        add(service, op, r)
    return rate


def cpu_ms(body: list) -> float:
    return sum(st.ms for st in body if isinstance(st, Cpu))


NICE = [3, 4, 5, 6, 8, 10, 12, 16, 20, 24, 32, 40, 48, 64, 80, 96, 128]
OBJECTIVES = [0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]


def nice(x: float, steps: list) -> float:
    return next((n for n in steps if n >= x), steps[-1])


def times(domain: dict, rate: dict, disk: dict[str, float], misses: float = 0.12, trip: float = 0.9) -> tuple[dict, dict]:
    """Expected ms of every operation in a healthy system, and connections in use per link, for all instances together."""
    services, took, links = domain["services"], {}, {}

    def of(service, op):
        if (service, op) not in took:
            total, groups, held, db = 0.0, {}, 0.0, None
            for st in services[service][2]["ops"][op]:
                t, parts = 0.0, []
                if isinstance(st, Cpu):
                    t = st.ms * 1.15
                elif isinstance(st, Wait):
                    t = st.base + st.ms
                elif isinstance(st, Read):
                    t = st.n * disk[service] * 1.15
                elif isinstance(st, Call):
                    parts = [(st.to, st.op, st.n * st.p)]
                elif isinstance(st, Cached):
                    parts = [(st.cache, "get", st.n * st.p), (st.to, st.op, st.n * st.p * misses), (st.cache, "set", st.n * st.p * misses)]
                elif isinstance(st, Commit):
                    parts = [(st.db, "commit", 1.0)]
                for to, name, n in parts:
                    each = trip + of(to, name)
                    t += n * each
                    if to != db:
                        links[service, to] = links.get((service, to), 0.0) + rate.get((service, op), 0.0) * n * each * 1e-3
                if getattr(st, "group", 0):
                    groups[st.group] = max(groups.get(st.group, 0.0), t)
                else:
                    total += t
                if isinstance(st, Begin):
                    db, held = st.db, total
                elif isinstance(st, Commit):
                    links[service, db] = links.get((service, db), 0.0) + rate.get((service, op), 0.0) * (total - held) * 1e-3
                    db = None
            took[service, op] = total + sum(groups.values())
        return took[service, op]

    for service in services:
        for op in services[service][2]["ops"]:
            of(service, op)
    return took, links


def build(name: str, seed: int, busy: float = 0.5, traffic: float = 2.0, spare: float = 3.0, slack: float = 2.6) -> System:
    """The system of a company. `busy`: mean utilization of the hosts that run services; `traffic`: factor on all requests;
    `spare`: how many times more workers and connections there are than are used on average; `slack`: objective over mean time."""
    r, balance = random.Random(f"{name} {seed}"), random.Random(f"balancing {name} {seed}")
    d = DOMAINS[name]()
    vary = lambda spread: r.uniform(1 - spread, 1 + spread)  # noqa: E731
    for e, (service, op, rate, objective) in d["endpoints"].items():
        d["endpoints"][e] = service, op, round(rate * traffic * vary(0.25), 2), objective
    for _, _, more in d["services"].values():
        for op, body in more["ops"].items():
            more["ops"][op] = [replace(st, ms=round(st.ms * vary(0.2), 4)) if isinstance(st, Cpu) else st for st in body]
    names = list(d["services"])
    kinds = {s: d["services"][s][0] for s in names}
    count = {s: d["services"][s][1] + (r.random() < 0.3 and kinds[s] == "service" and s != "gateway") for s in names}
    rate = rates(d)
    load = {s: sum(rate.get((s, op), 0.0) * cpu_ms(body) for op, body in d["services"][s][2]["ops"].items()) * 1e-3 for s in names}
    apps = [s for s in names if kinds[s] == "service"]

    # hosts for services: enough 4-core machines, the instances spread so that all are about equally busy
    n_hosts = r.randint(6, 9)
    zones = ["a", "b", "c"]
    hosts = {f"node-{k + 1}": (4, zones[k % 3]) for k in range(n_hosts)}
    total = {h: 0.0 for h in hosts}
    placed = {s: [] for s in names}
    pieces = sorted(((load[s] / count[s], s) for s in apps for _ in range(count[s])), key=lambda p: (-p[0], p[1]))
    for x, s in pieces:
        free = [h for h in hosts if h not in placed[s]] or list(hosts)
        h = min(free, key=lambda h: (total[h] + r.random() * 0.02, h))
        placed[s].append(h)
        total[h] += x
    factor = busy * 4 * n_hosts / sum(load[s] for s in apps)
    for s in apps:
        placed[s].sort()
        ops = d["services"][s][2]["ops"]
        for op, body in ops.items():
            ops[op] = [replace(st, ms=round(st.ms * factor, 4)) if isinstance(st, Cpu) else st for st in body]
    disk = {}
    for s in names:
        if kinds[s] == "database":  # a quarter to two fifths busy, processors and disk
            more = d["services"][s][2]
            f = r.uniform(0.26, 0.4) * more.get("cores", 4) / load[s]
            reads = sum(rate.get((s, op), 0.0) * st.n for op, body in more["ops"].items() for st in body if isinstance(st, Read))
            more["disk_ms"] = disk[s] = round(r.uniform(0.22, 0.38) * more.get("channels", 4) / reads * 1000, 4)
            more["ops"] = {op: [replace(st, ms=round(st.ms * f, 4)) if isinstance(st, Cpu) else st for st in body] for op, body in more["ops"].items()}
    k = 0
    for s in names:
        if kinds[s] in ("database", "cache"):
            k += 1
            h = f"{'db' if kinds[s] == 'database' else 'mem'}-{k}"
            hosts[h] = d["services"][s][2].pop("cores", 2), r.choice(zones)
            placed[s] = [h]
        elif kinds[s] == "external":
            placed[s] = [""]

    # workers, connections and objectives: some times what is needed when all is well
    took, links = times(d, rate, disk)
    services = {}
    for s in names:
        kind, _, more = d["services"][s]
        more = dict(more)
        workers = more.pop("workers")
        if kind == "service" and workers < 1000:
            used = sum(rate.get((s, op), 0.0) * took[s, op] for op in more["ops"]) * 1e-3 / count[s]
            workers = nice(spare * vary(0.15) * used + 2 * used ** 0.5 + 2, NICE)
            more["connections"] = {t: nice(spare * vary(0.15) * n / count[s] + 2 * (n / count[s]) ** 0.5 + 1, NICE) for (c, t), n in links.items() if c == s}
        services[s] = Service(kind, placed[s], workers, balance=int(kind == "service" and s != "gateway" and balance.random() < 0.4), **more)
    endpoints = {e: (s, op, x, nice(slack * took[s, op] * 1e-3, OBJECTIVES)) for e, (s, op, x, _) in d["endpoints"].items()}
    return System(seed, hosts, services, endpoints, d["tables"], d["spaces"])
