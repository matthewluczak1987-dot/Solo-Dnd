#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""
Worldgen — the authoritative source of persistent world state.

The DM narrates; this tool decides. Every place, person, faction, rumour,
dungeon room and travel encounter that should still be true next session
comes from here and is saved to campaigns/<name>/world.json, which is
committed with the rest of the campaign. If it is not in world.json, it has
not happened yet.

    ./tools/worldgen.py init ashfall --seed 1234 --level 1
    ./tools/worldgen.py show ashfall              # region overview
    ./tools/worldgen.py look ashfall "Millbrook"  # detail a place (generated on first look)
    ./tools/worldgen.py npc ashfall new --at s1 --role "ferryman"
    ./tools/worldgen.py travel ashfall s1 d3 --go
    ./tools/worldgen.py encounter ashfall --difficulty moderate
    ./tools/worldgen.py ask ashfall "Is the blacksmith home?" --odds likely
    ./tools/worldgen.py set ashfall n-s1-2 status dead
    ./tools/worldgen.py note ashfall d3 "PCs collapsed the east tunnel"

Design rules:
  * Deterministic. Everything derives from the world seed. Detail for an
    entity is seeded from (seed, entity id), so it comes out the same no
    matter which order places are visited in.
  * Lazy. The region skeleton is made at `init`; settlements and dungeons
    are fleshed out the first time they are looked at, then frozen.
  * Once saved, canon. Generated detail is never regenerated. Changes made
    in play go through `set` / `note`, which edit the saved record.
  * Rules: D&D 2024 (5.5e). Encounter budgets use the 2024 DMG XP-per-
    character table. Stat blocks are NOT reproduced here — look them up in
    your Monster Manual with candlekeep.

Lines marked GUESS are values written from memory that should be checked
against the 2024 books you own.
"""

import argparse
import hashlib
import heapq
import itertools
import json
import math
import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CAMPAIGNS_DIR = Path(os.environ.get("WORLDGEN_CAMPAIGNS", REPO_ROOT / "campaigns"))
FORMAT_VERSION = 1

# ---------------------------------------------------------------------------
# Rules tables (D&D 2024)
# ---------------------------------------------------------------------------

# XP budget per character, by level: (Low, Moderate, High).
# 2024 DMG "XP Budget per Character" table. High column spot-checked against
# blogofholding.com/?p=8402 (levels 1, 5, 11, 17, 20); Low/Moderate are GUESS.
XP_BUDGET = {
    1: (50, 75, 100),        2: (100, 150, 200),      3: (150, 225, 400),
    4: (250, 375, 500),      5: (500, 750, 1100),     6: (600, 1000, 1400),
    7: (750, 1300, 1700),    8: (1000, 1700, 2100),   9: (1300, 2000, 2600),
    10: (1600, 2300, 3100),  11: (1900, 2900, 4100),  12: (2200, 3700, 4700),
    13: (2600, 4200, 5400),  14: (2900, 4900, 6200),  15: (3300, 5400, 7800),
    16: (3800, 6100, 9800),  17: (4500, 7200, 11700), 18: (5000, 8700, 14200),
    19: (5500, 10700, 17200), 20: (6400, 13200, 22000),
}
DIFFICULTIES = ("low", "moderate", "high")

XP_BY_CR = {
    "0": 10, "1/8": 25, "1/4": 50, "1/2": 100, "1": 200, "2": 450, "3": 700,
    "4": 1100, "5": 1800, "6": 2300, "7": 2900, "8": 3900, "9": 5000,
    "10": 5900,
}

# Travel pace, miles per day (2024 PHB: Fast 30, Normal 24, Slow 18).
MILES_PER_DAY = {"fast": 30, "normal": 24, "slow": 18}

# The solo-dm skill caps a fight at 3 enemies: action economy kills solo PCs.
MAX_ENEMIES = 3

# Monsters by theme: (name, CR). Names as in the 2024 Monster Manual / SRD 5.2.
# GUESS: names and CRs from memory. Verify each against your Monster Manual
# with `candlekeep search <mm> "<name>"` before running the stat block.
MONSTERS = {
    "bandits":     [("Bandit", "1/8"), ("Scout", "1/2"), ("Tough", "1/2"),
                    ("Spy", "1"), ("Bandit Captain", "2"), ("Knight", "3")],
    "goblinoids":  [("Goblin Warrior", "1/4"), ("Wolf", "1/4"),
                    ("Hobgoblin Warrior", "1/2"), ("Worg", "1/2"),
                    ("Goblin Boss", "1"), ("Bugbear Warrior", "1"),
                    ("Hobgoblin Captain", "3")],
    "undead":      [("Skeleton", "1/4"), ("Zombie", "1/4"), ("Shadow", "1/2"),
                    ("Ghoul", "1"), ("Specter", "1"), ("Ghast", "2"),
                    ("Wight", "3"), ("Mummy", "3"), ("Ghost", "4"),
                    ("Wraith", "5"), ("Vampire Spawn", "5")],
    "cult":        [("Cultist", "1/8"), ("Shadow", "1/2"), ("Imp", "1"),
                    ("Quasit", "1"), ("Cultist Fanatic", "2"), ("Priest", "2"),
                    ("Mage", "6")],
    "arcane":      [("Flying Sword", "1/4"), ("Animated Armor", "1"),
                    ("Imp", "1"), ("Gargoyle", "2"), ("Mage", "6")],
    "underdark":   [("Giant Rat", "1/8"), ("Giant Centipede", "1/4"),
                    ("Swarm of Rats", "1/4"), ("Gray Ooze", "1/2"),
                    ("Rust Monster", "1/2"), ("Carrion Crawler", "2"),
                    ("Gelatinous Cube", "2"), ("Mimic", "2"),
                    ("Ochre Jelly", "2"), ("Basilisk", "3")],
    "forest":      [("Wolf", "1/4"), ("Dire Wolf", "1"), ("Giant Spider", "1"),
                    ("Brown Bear", "1"), ("Dryad", "1"), ("Giant Boar", "2"),
                    ("Owlbear", "3"), ("Werewolf", "3")],
    "swamp":       [("Stirge", "1/8"), ("Giant Frog", "1/4"), ("Crocodile", "1/2"),
                    ("Will-o'-Wisp", "2"), ("Giant Constrictor Snake", "2"),
                    ("Green Hag", "3")],
    "hills":       [("Harpy", "1"), ("Ogre", "2"), ("Griffon", "2"),
                    ("Manticore", "3"), ("Ettin", "4"), ("Hill Giant", "5"),
                    ("Troll", "5")],
    "plains":      [("Hyena", "0"), ("Gnoll Warrior", "1/2"), ("Lion", "1"),
                    ("Ankheg", "2"), ("Wereboar", "4")],
    "coast":       [("Giant Crab", "1/8"), ("Sahuagin Warrior", "1/2"),
                    ("Harpy", "1"), ("Merrow", "2"), ("Water Elemental", "5")],
}

BIOMES = ("forest", "hills", "swamp", "plains", "coast")

# ---------------------------------------------------------------------------
# Flavour tables (original content)
# ---------------------------------------------------------------------------

SETTLE_PRE = ["Ash", "Thorn", "Mill", "Cold", "Red", "Wick", "Stone", "Hollow",
              "Briar", "Elder", "Gull", "Raven", "Salt", "Oak", "Fen", "Kettle",
              "Lark", "Moss", "Pike", "Grey", "Copper", "Wolf", "Bram", "Dun"]
SETTLE_SUF = ["ford", "wick", "stead", "mere", "barrow", "gate", "holm",
              "bridge", "brook", "hollow", "fell", "haven", "cross", "well",
              "moor", "field"]
SITE_ADJ = ["Weeping", "Sunken", "Hollow", "Broken", "Drowned", "Whispering",
            "Black", "Forgotten", "Burning", "Silent", "Crooked", "Ashen",
            "Howling", "Pale", "Shattered", "Thorned"]
SITE_NOUN = {
    "cave": ["Caves", "Grotto", "Warrens", "Hollows"],
    "ruin": ["Keep", "Abbey", "Manor", "Watchtower"],
    "crypt": ["Barrow", "Crypt", "Tomb", "Ossuary"],
    "tower": ["Tower", "Spire", "Observatory"],
    "mine": ["Mine", "Delve", "Quarry", "Shafts"],
    "shrine": ["Shrine", "Altar", "Standing Stones", "Chapel"],
    "lair": ["Den", "Lair", "Nest", "Hollow"],
    "camp": ["Camp", "Stockade", "Hideout"],
}
SITE_THEMES = {
    "cave": ["goblinoids", "bandits", "BIOME"],
    "ruin": ["undead", "bandits", "cult"],
    "crypt": ["undead"],
    "tower": ["arcane", "cult"],
    "mine": ["underdark", "goblinoids"],
    "shrine": ["cult", "BIOME"],
    "lair": ["BIOME"],
    "camp": ["bandits", "goblinoids"],
}
SYL_A = ["al", "be", "cor", "da", "el", "fen", "gar", "ha", "is", "ja", "ka",
         "lo", "mar", "ne", "or", "pe", "quin", "ro", "sa", "tal", "u", "ve",
         "wy", "ya", "zo", "bran", "mi", "tor", "ser", "ade"]
SYL_B = ["ric", "na", "wen", "dor", "lin", "mund", "ra", "sa", "thea", "vin",
         "ra", "dric", "elle", "o", "an", "is", "eth", "ia", "ard", "ys"]
SURNAME_A = ["Black", "Tall", "Fair", "Iron", "Hollow", "Quick", "Stone",
             "Green", "Ash", "Marsh", "Under", "Bright", "Crane", "Hawk"]
SURNAME_B = ["wood", "hill", "water", "smith", "brook", "bottle", "mantle",
             "thorn", "wright", "field", "foot", "shaw", "wick", "ward"]
SPECIES = (["Human"] * 8 + ["Dwarf"] * 2 + ["Elf"] * 2 + ["Halfling"] * 2 +
           ["Gnome", "Orc", "Dragonborn", "Tiefling", "Goliath", "Aasimar"])
TRAITS = ["laughs at their own jokes", "never meets your eye", "fidgets with a coin",
          "speaks in a slow, careful drawl", "overly formal", "chews on a pipe stem",
          "hums old hymns", "blunt to the point of rudeness", "nervous and talkative",
          "warm but nosy", "suspicious of strangers", "boasts constantly",
          "quotes their late mother", "has a hacking cough", "always eating something"]
WANTS = ["to pay off a debt before the season turns", "news of a missing sibling",
         "to be left alone", "a rival's business to fail", "to leave this place for good",
         "respect from the town council", "a cure for a sick child",
         "to recover a stolen heirloom", "proof that a neighbour is lying",
         "a reliable escort for a shipment", "revenge for an old betrayal",
         "to marry above their station"]
SECRETS = ["informs for {faction}", "owes {faction} a large sum",
           "witnessed something at {site} and has told no one",
           "is not who they claim to be", "skims from their employer",
           "once ran with bandits", "hides a relic taken from {site}",
           "is secretly sympathetic to {faction}", "has no secret worth knowing"]
ATTITUDES = ["Friendly", "Indifferent", "Indifferent", "Indifferent", "Hostile"]
FACTION_KINDS = [
    ("thieves' guild", "control the black market along the roads"),
    ("cult", "awaken something sleeping beneath {site}"),
    ("mercenary company", "win a land grant by clearing {site}"),
    ("noble house", "reclaim ancestral rights to {settlement}"),
    ("druid circle", "drive settlers back from the wild near {site}"),
    ("merchant league", "monopolise trade through {settlement}"),
    ("knightly order", "purge the evil at {site}"),
    ("smugglers' ring", "move contraband through {settlement} unnoticed"),
]
FACTION_ADJ = ["Ashen", "Crimson", "Silver", "Iron", "Gilded", "Hollow",
               "Verdant", "Black", "Pale", "Wandering"]
FACTION_NOUN = ["Hand", "Lantern", "Circle", "Company", "Thorn", "Crown",
                "Compact", "Coil", "Banner", "Veil"]
FACTION_RELATIONS = ["allied", "wary", "rivals", "at war", "indifferent"]
SITE_HOOKS = ["a caravan vanished on the trail past it",
              "lights have been seen there at night",
              "a child wandered in and came back changed",
              "the dead in the nearby graveyard are restless",
              "a prospector claims there is silver in it",
              "something has been taking livestock nearby",
              "a scholar is offering coin for anything recovered from it",
              "its old lord's heir wants it reclaimed"]
MCGUFFINS = ["a sealed reliquary", "a stolen ledger of debts", "a captive heir",
             "a map to somewhere deeper", "a cursed crown", "an unhatched egg",
             "the missing caravan's strongbox", "a bell that must not be rung",
             "a wizard's journal", "a shard of a broken holy symbol"]
ROOM_FEATURES = ["collapsed ceiling, rubble underfoot", "dripping water and a shallow pool",
                 "faded murals of a forgotten battle", "a cold draft from a crack in the wall",
                 "bones heaped in a corner", "an overturned table and scattered papers",
                 "roots breaking through the stone", "a rusted portcullis, half raised",
                 "a smouldering firepit, recently used", "strange scratch marks on the floor",
                 "a narrow ledge over a dark drop", "a shrine with a defaced idol"]
TRAPS = [("pressure-plate darts", "DEX", "piercing"),
         ("collapsing floor", "DEX", "bludgeoning"),
         ("poison needle lock", "CON", "poison"),
         ("swinging blade", "DEX", "slashing"),
         ("glyph of fire", "DEX", "fire"),
         ("rune of cold", "CON", "cold")]
PUZZLES = ["a door that opens only when the murals are read in order",
           "three levers, one of which floods the room",
           "a riddle carved above a sealed arch",
           "a weighted scale that must be balanced with what you carry",
           "a mirror that shows the room as it was a century ago"]
TWISTS = ["the 'prisoner' here is in league with the boss",
          "a rival party got here first and is badly wounded",
          "the way back has collapsed; another exit must be found",
          "the boss is not hostile — it wants to bargain",
          "the treasure is a fake; the real one was moved deeper"]
SERVICES = {
    "hamlet": ["a common room in someone's house", "a shrine"],
    "village": ["an inn", "a shrine", "a smithy", "a general store"],
    "town": ["two inns", "a temple", "a smithy", "a general store",
             "a market", "a stable", "a guard post"],
    "city": ["many inns", "several temples", "an armourer", "a guildhall",
             "a market district", "a library", "a city watch", "a bank"],
}
SETTLE_FEATURES = ["built around an old stone bridge", "ringed by a wooden palisade",
                   "famous for its cider", "half-flooded every spring",
                   "watched over by a ruined tower", "dominated by a large temple",
                   "a crossroads market every tenth day", "known for its fine horses",
                   "recovering from a recent fire", "suspicious of outsiders",
                   "home to a retired adventurer", "sits on a hill above the mist"]
SETTLE_PROBLEMS = ["wolves are bolder than they should be", "the well has turned bitter",
                   "a tax collector has gone missing", "two families are feuding",
                   "the harvest is failing", "strangers have been buying up land",
                   "people are having the same nightmare", "the road out is unsafe"]
ROLES_BY_SIZE = {
    "hamlet": ["headwoman/headman", "farmer", "hermit"],
    "village": ["innkeeper", "priest", "smith", "reeve"],
    "town": ["innkeeper", "priest", "smith", "mayor", "merchant", "guard captain"],
    "city": ["innkeeper", "high priest", "guildmaster", "magistrate", "fence",
             "watch captain"],
}

# ---------------------------------------------------------------------------
# Randomness
# ---------------------------------------------------------------------------


def sub_rng(seed, *keys):
    """A Random seeded from the world seed plus keys — order independent."""
    material = ":".join([str(seed)] + [str(k) for k in keys])
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return random.Random(int(digest[:16], 16))


def event_rng(world, label):
    """A Random for an in-play event. Advances a counter saved in the world,
    so results are fresh each call but the whole history replays from seed."""
    world["rng_counter"] = world.get("rng_counter", 0) + 1
    return sub_rng(world["seed"], "event", world["rng_counter"], label)


def cr_value(cr):
    if "/" in cr:
        a, b = cr.split("/")
        return int(a) / int(b)
    return float(cr)


def tier(level):
    return 1 if level <= 4 else 2 if level <= 10 else 3 if level <= 16 else 4


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def person_name(rng):
    first = rng.choice(SYL_A) + rng.choice(SYL_B)
    if rng.random() < 0.3:
        first = rng.choice(SYL_A) + rng.choice(SYL_A) + rng.choice(SYL_B)
    last = rng.choice(SURNAME_A) + rng.choice(SURNAME_B)
    return f"{first.capitalize()} {last}"


def unique(rng, make, used):
    for _ in range(200):
        name = make(rng)
        if name.lower() not in used:
            used.add(name.lower())
            return name
    name = f"{make(rng)} {len(used)}"
    used.add(name.lower())
    return name


# ---------------------------------------------------------------------------
# Encounters
# ---------------------------------------------------------------------------


def budget(level, difficulty, party_size):
    level = max(1, min(20, level))
    return XP_BUDGET[level][DIFFICULTIES.index(difficulty)] * party_size


def build_encounter(rng, theme, level, difficulty="moderate", party_size=2,
                    max_enemies=MAX_ENEMIES):
    """Pick up to max_enemies monsters from a theme whose total XP fits the
    2024 budget. Prefers combinations that use 70-100% of the budget."""
    pool = MONSTERS[theme]
    cap = budget(level, difficulty, party_size)
    combos = []
    for n in range(1, max_enemies + 1):
        for combo in itertools.combinations_with_replacement(pool, n):
            xp = sum(XP_BY_CR[cr] for _, cr in combo)
            if xp <= cap:
                combos.append((xp, combo))
    if not combos:
        weakest = min(pool, key=lambda m: cr_value(m[1]))
        combos = [(XP_BY_CR[weakest[1]], (weakest,))]
    best = max(xp for xp, _ in combos)
    good = [c for c in combos if c[0] >= max(best * 0.85, cap * 0.7)] or \
        [c for c in combos if c[0] == best]
    good.sort(key=lambda c: (c[0], [m[0] for m in c[1]]))
    xp, combo = rng.choice(good)
    counts = {}
    for name, cr in combo:
        counts.setdefault((name, cr), 0)
        counts[(name, cr)] += 1
    monsters = [{"name": n, "cr": cr, "count": c, "xp_each": XP_BY_CR[cr]}
                for (n, cr), c in sorted(counts.items(), key=lambda kv: -cr_value(kv[0][1]))]
    return {"theme": theme, "difficulty": difficulty, "level": level,
            "party_size": party_size, "budget": cap, "xp": xp,
            "monsters": monsters}


def describe_encounter(enc):
    parts = [f"{m['count']}x {m['name']} (CR {m['cr']})" for m in enc["monsters"]]
    return (f"{', '.join(parts)} — {enc['xp']}/{enc['budget']} XP, "
            f"{enc['difficulty']}, level {enc['level']} x{enc['party_size']}")


# ---------------------------------------------------------------------------
# World skeleton (init)
# ---------------------------------------------------------------------------


def biome_at(world, x, y):
    q = (0 if x < 40 else 1) + (0 if y < 40 else 2)
    return world["region"]["quadrants"][q]


def dist(a, b):
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


def new_world(name, seed, level, party_size):
    rng = sub_rng(seed, "skeleton")
    quadrants = [rng.choice(BIOMES) for _ in range(4)]
    world = {
        "format": FORMAT_VERSION, "name": name, "seed": seed,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "party": {"level": level, "size": party_size, "location": None},
        "clock": {"day": 1}, "rng_counter": 0,
        "region": {"quadrants": quadrants, "size_miles": 80,
                   "name": rng.choice(SITE_ADJ) + " " +
                   rng.choice(["Marches", "Vale", "Reach", "Downs", "Wilds"])},
        "settlements": {}, "sites": {}, "factions": {}, "npcs": {},
        "roads": [], "log": [],
    }
    used = set()

    sizes = ["town", "town", "village", "village", "village", "hamlet", "hamlet"]
    for i, size in enumerate(sizes, 1):
        sid = f"s{i}"
        if i == 1:
            x, y = 40 + rng.uniform(-8, 8), 40 + rng.uniform(-8, 8)
        else:
            for _ in range(100):
                x, y = rng.uniform(4, 76), rng.uniform(4, 76)
                if all(math.hypot(x - s["x"], y - s["y"]) > 14
                       for s in world["settlements"].values()):
                    break
        pop = {"hamlet": (20, 90), "village": (100, 900),
               "town": (1000, 5000), "city": (6000, 20000)}[size]
        world["settlements"][sid] = {
            "id": sid, "kind": "settlement", "size": size,
            "name": unique(rng, lambda r: r.choice(SETTLE_PRE) + r.choice(SETTLE_SUF), used),
            "x": round(x, 1), "y": round(y, 1),
            "population": rng.randint(*pop),
            "feature": rng.choice(SETTLE_FEATURES),
            "detailed": False, "notes": [],
        }
        world["settlements"][sid]["biome"] = biome_at(world, x, y)
    world["party"]["location"] = "s1"

    # Roads: minimum spanning tree over settlements, plus one extra link.
    ids = list(world["settlements"])
    S = world["settlements"]
    in_tree, edges = {ids[0]}, []
    while len(in_tree) < len(ids):
        a, b = min(((a, b) for a in in_tree for b in ids if b not in in_tree),
                   key=lambda e: dist(S[e[0]], S[e[1]]))
        edges.append((a, b))
        in_tree.add(b)
    extra = sorted(((a, b) for a, b in itertools.combinations(ids, 2)
                    if (a, b) not in edges and (b, a) not in edges),
                   key=lambda e: dist(S[e[0]], S[e[1]]))
    if extra:
        edges.append(extra[0])
    world["roads"] = [{"a": a, "b": b, "miles": round(dist(S[a], S[b]) * 1.2, 1),
                       "kind": "road"} for a, b in edges]

    # Dungeons / sites.
    kinds = list(SITE_THEMES)
    adjs = rng.sample(SITE_ADJ, 9)  # one adjective per site, so names stay distinct
    for i in range(1, 10):
        did = f"d{i}"
        for _ in range(100):
            x, y = rng.uniform(2, 78), rng.uniform(2, 78)
            if all(math.hypot(x - s["x"], y - s["y"]) > 6
                   for s in list(S.values()) + list(world["sites"].values())):
                break
        kind = rng.choice(kinds)
        biome = biome_at(world, x, y)
        theme = rng.choice(SITE_THEMES[kind])
        if theme == "BIOME":
            theme = biome
        far = math.hypot(x - S["s1"]["x"], y - S["s1"]["y"])
        offset = 0 if far < 20 else 1 if far < 35 else 2
        site = {
            "id": did, "kind": "site", "type": kind, "biome": biome, "theme": theme,
            "name": unique(rng, lambda r, a=adjs[i - 1]: f"The {a} {r.choice(SITE_NOUN[kind])}", used),
            "x": round(x, 1), "y": round(y, 1),
            "level_offset": offset, "hook": rng.choice(SITE_HOOKS),
            "mcguffin": rng.choice(MCGUFFINS), "status": "unexplored",
            "detailed": False, "notes": [],
        }
        world["sites"][did] = site
        near = sorted(S.values(), key=lambda s: dist(s, site))[:2]
        for s in near:
            world["roads"].append({"a": s["id"], "b": did,
                                   "miles": round(dist(s, site) * 1.3, 1),
                                   "kind": "trail"})

    # Factions.
    kinds = rng.sample(FACTION_KINDS, 3)
    fids = []
    for i, (fkind, goal) in enumerate(kinds, 1):
        fid = f"f{i}"
        fids.append(fid)
        site = world["sites"][rng.choice(list(world["sites"]))]
        settle = S[rng.choice(ids)]
        base = settle if fkind in ("thieves' guild", "noble house", "merchant league",
                                   "knightly order", "smugglers' ring") else site
        world["factions"][fid] = {
            "id": fid, "kind": "faction", "type": fkind,
            "name": unique(rng, lambda r: f"The {r.choice(FACTION_ADJ)} {r.choice(FACTION_NOUN)}", used),
            "goal": goal.format(site=site["name"], settlement=settle["name"]),
            "goal_refs": [site["id"], settle["id"]],
            "base": base["id"], "leader": f"n-{fid}-0",
            "attitude_to_party": "Indifferent", "relations": {}, "notes": [],
        }
        leader = make_npc(sub_rng(seed, "npc", f"n-{fid}-0"), world, f"n-{fid}-0",
                          role=f"leader of {world['factions'][fid]['name']}",
                          home=base["id"], faction=fid)
        world["npcs"][leader["id"]] = leader
    for a, b in itertools.combinations(fids, 2):
        rel = rng.choice(FACTION_RELATIONS)
        world["factions"][a]["relations"][b] = rel
        world["factions"][b]["relations"][a] = rel

    log(world, "init", f"World '{name}' created from seed {seed}.")
    return world


# ---------------------------------------------------------------------------
# Lazy detail
# ---------------------------------------------------------------------------


def make_npc(rng, world, nid, role, home, faction=None):
    factions = list(world["factions"].values())
    sites = list(world["sites"].values())
    secret = rng.choice(SECRETS)
    fac_for_secret = rng.choice(factions)["name"] if factions else "a distant power"
    secret = secret.format(faction=fac_for_secret,
                           site=rng.choice(sites)["name"] if sites else "the old ruin")
    return {
        "id": nid, "kind": "npc", "name": person_name(rng), "role": role,
        "species": rng.choice(SPECIES), "trait": rng.choice(TRAITS),
        "want": rng.choice(WANTS), "secret": secret,
        "attitude": rng.choice(ATTITUDES), "home": home, "faction": faction,
        "status": "alive", "notes": [],
    }


def detail_settlement(world, s):
    rng = sub_rng(world["seed"], "detail", s["id"])
    s["services"] = list(SERVICES[s["size"]])
    s["problem"] = rng.choice(SETTLE_PROBLEMS)
    s["npc_ids"] = []
    for i, role in enumerate(ROLES_BY_SIZE[s["size"]], 1):
        nid = f"n-{s['id']}-{i}"
        if nid not in world["npcs"]:
            world["npcs"][nid] = make_npc(sub_rng(world["seed"], "npc", nid),
                                          world, nid, role, s["id"])
        s["npc_ids"].append(nid)
    # Rumours point at real sites; some are wrong. The truth flag is DM-only.
    nearby = sorted(world["sites"].values(), key=lambda d: dist(d, s))[:4]
    s["rumours"] = []
    for d in rng.sample(nearby, min(3, len(nearby))):
        true = rng.random() < 0.7
        if true:
            text = f"They say {d['hook']} — out at {d['name']}."
        else:
            wrong = rng.choice([h for h in SITE_HOOKS if h != d["hook"]])
            text = f"They say {wrong} — out at {d['name']}."
        s["rumours"].append({"site": d["id"], "text": text, "true": true})
    s["detailed"] = True
    log(world, "detail", f"Detailed settlement {s['id']} {s['name']}.")


def detail_site(world, d):
    rng = sub_rng(world["seed"], "detail", d["id"])
    level = max(1, world["party"]["level"] + d["level_offset"])
    size = world["party"]["size"]
    t = tier(level)
    dc_easy, dc_hard = {1: (12, 14), 2: (14, 16), 3: (16, 18), 4: (18, 20)}[t]  # GUESS
    dmg = {1: ("2d10", "4d10"), 2: ("4d10", "10d10"),
           3: ("10d10", "18d10"), 4: ("10d10", "24d10")}[t]  # GUESS (2014 DMG trap table)

    layout = ["entrance", "guardian", "trap", "twist", "boss", "reward"]
    extras = rng.randint(0, 2)
    for _ in range(extras):
        layout.insert(rng.randint(1, 4), rng.choice(["empty", "guardian", "puzzle"]))
    rooms = []
    for i, kind in enumerate(layout, 1):
        room = {"id": f"{d['id']}-r{i}", "kind": kind,
                "feature": rng.choice(ROOM_FEATURES), "cleared": False}
        if kind == "guardian":
            room["encounter"] = build_encounter(rng, d["theme"], level, "low", size)
        elif kind == "boss":
            room["encounter"] = build_encounter(rng, d["theme"], level, "high", size)
            room["mcguffin"] = d["mcguffin"]
        elif kind == "twist":
            room["twist"] = rng.choice(TWISTS)
            if rng.random() < 0.5:
                room["encounter"] = build_encounter(rng, d["theme"], level, "moderate", size)
        elif kind == "trap":
            name, save, dtype = rng.choice(TRAPS)
            deadly = rng.random() < 0.3
            room["trap"] = {"name": name, "save": save,
                            "dc": dc_hard if deadly else dc_easy,
                            "damage": f"{dmg[1] if deadly else dmg[0]} {dtype}",
                            "spot_dc": dc_easy}
        elif kind == "puzzle":
            room["puzzle"] = rng.choice(PUZZLES)
        elif kind == "reward":
            # GUESS: hoard size by tier; pick magic items from the 2024 DMG tables.
            coin = {1: "4d6 x 10 gp", 2: "8d6 x 10 gp", 3: "6d6 x 100 gp", 4: "8d6 x 1,000 gp"}[t]
            rarity = {1: "common or uncommon", 2: "uncommon or rare",
                      3: "rare or very rare", 4: "very rare or legendary"}[t]
            room["treasure"] = {"coin": coin, "magic_items": f"1 {rarity} item",
                                "rolled": False}
        rooms.append(room)
    d["level_built_for"] = level
    d["rooms"] = rooms
    d["detailed"] = True
    log(world, "detail", f"Detailed site {d['id']} {d['name']} for level {level}.")


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def die(msg, code=1):
    print(f"worldgen: {msg}", file=sys.stderr)
    sys.exit(code)


def world_path(campaign):
    return CAMPAIGNS_DIR / campaign / "world.json"


def load_world(campaign):
    path = world_path(campaign)
    if not path.is_file():
        die(f"no world for campaign {campaign!r} at {path}\n"
            f"  Create one: ./tools/worldgen.py init {campaign} --seed <number>")
    return json.loads(path.read_text(encoding="utf-8"))


def save_world(campaign, world):
    path = world_path(campaign)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(world, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def log(world, kind, text):
    world["log"].append({"day": world["clock"]["day"], "kind": kind, "text": text})


def all_entities(world):
    for key in ("settlements", "sites", "factions", "npcs"):
        yield from world[key].values()


def resolve(world, ref):
    ents = {e["id"]: e for e in all_entities(world)}
    if ref in ents:
        return ents[ref]
    needle = ref.lower()
    hits = [e for e in ents.values() if needle in e["name"].lower()]
    if not hits:
        die(f"nothing in the world matches {ref!r} — try `show`")
    if len(hits) > 1:
        exact = [e for e in hits if e["name"].lower() == needle]
        if len(exact) == 1:
            return exact[0]
        die(f"{ref!r} is ambiguous: " + ", ".join(f"{e['id']} {e['name']}" for e in hits))
    return hits[0]


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def name_of(world, eid):
    for e in all_entities(world):
        if e["id"] == eid:
            return e["name"]
    return eid


def fmt_npc(world, n, dm=True):
    lines = [f"[{n['id']}] {n['name']} — {n['species']} {n['role']}"
             f"{' (' + n['status'] + ')' if n['status'] != 'alive' else ''}",
             f"    manner: {n['trait']}; attitude: {n['attitude']}",
             f"    wants: {n['want']}"]
    if n.get("faction"):
        lines.append(f"    faction: {name_of(world, n['faction'])}")
    if dm:
        lines.append(f"    (DM) secret: {n['secret']}")
    lines += [f"    note: {x}" for x in n.get("notes", [])]
    return "\n".join(lines)


def fmt_settlement(world, s, dm=True):
    out = [f"# [{s['id']}] {s['name']} — {s['size']}, pop. {s['population']}, {s['biome']}",
           f"{s['feature'].capitalize()}."]
    if s.get("detailed"):
        out.append(f"Trouble: {s['problem']}.")
        out.append("Services: " + ", ".join(s["services"]) + ".")
        out.append("\n## People")
        out += [fmt_npc(world, world["npcs"][nid], dm) for nid in s["npc_ids"]]
        extra = [n for n in world["npcs"].values()
                 if n["home"] == s["id"] and n["id"] not in s["npc_ids"]]
        out += [fmt_npc(world, n, dm) for n in extra]
        out.append("\n## Rumours")
        for r in s["rumours"]:
            flag = f"  (DM: {'TRUE' if r['true'] else 'FALSE'})" if dm else ""
            out.append(f"- {r['text']}{flag}")
    out.append("\n## Roads")
    for r in world["roads"]:
        if s["id"] in (r["a"], r["b"]):
            other = r["b"] if r["a"] == s["id"] else r["a"]
            out.append(f"- {r['kind']} to [{other}] {name_of(world, other)}: {r['miles']} mi")
    out += [f"note: {x}" for x in s.get("notes", [])]
    return "\n".join(out)


def fmt_site(world, d, dm=True):
    out = [f"# [{d['id']}] {d['name']} — {d['type']} in the {d['biome']}, status: {d['status']}",
           f"Hook: {d['hook']}."]
    if not dm:
        return "\n".join(out)
    out.append(f"(DM) Theme: {d['theme']}. Holds: {d['mcguffin']}.")
    if d.get("detailed"):
        out.append(f"(DM) Built for party level {d['level_built_for']}.\n")
        for r in d["rooms"]:
            mark = " [cleared]" if r["cleared"] else ""
            out.append(f"## {r['id']} — {r['kind']}{mark}")
            out.append(f"   {r['feature']}")
            if "encounter" in r:
                out.append(f"   Encounter: {describe_encounter(r['encounter'])}")
            if "trap" in r:
                t = r["trap"]
                out.append(f"   Trap: {t['name']} — spot DC {t['spot_dc']}, "
                           f"DC {t['dc']} {t['save']} save, {t['damage']}")
            if "puzzle" in r:
                out.append(f"   Puzzle: {r['puzzle']}")
            if "twist" in r:
                out.append(f"   Twist: {r['twist']}")
            if "mcguffin" in r:
                out.append(f"   Here: {r['mcguffin']}")
            if "treasure" in r:
                tr = r["treasure"]
                out.append(f"   Treasure: {tr['coin']} + {tr['magic_items']}"
                           f"{' (rolled)' if tr['rolled'] else ' (roll when found)'}")
    else:
        out.append("(not yet detailed — `look` again to generate rooms)")
    out += [f"note: {x}" for x in d.get("notes", [])]
    return "\n".join(out)


def fmt_faction(world, f, dm=True):
    out = [f"# [{f['id']}] {f['name']} — {f['type']}",
           f"Based at: {name_of(world, f['base'])}. Attitude to party: {f['attitude_to_party']}."]
    if dm:
        out.append(f"(DM) Goal: {f['goal']}.")
        out.append("(DM) Relations: " + ", ".join(
            f"{name_of(world, k)} {v}" for k, v in f["relations"].items()))
    out.append(fmt_npc(world, world["npcs"][f["leader"]], dm))
    out += [f"note: {x}" for x in f.get("notes", [])]
    return "\n".join(out)


def fmt_entity(world, e, dm=True):
    return {"settlement": fmt_settlement, "site": fmt_site,
            "faction": fmt_faction, "npc": fmt_npc}[e["kind"]](world, e, dm)


# ---------------------------------------------------------------------------
# Travel
# ---------------------------------------------------------------------------


def route(world, a, b):
    graph = {}
    for r in world["roads"]:
        graph.setdefault(r["a"], []).append((r["b"], r))
        graph.setdefault(r["b"], []).append((r["a"], r))
    # Trails count double: off-road travel at roughly half pace. GUESS.
    cost = lambda r: r["miles"] * (1 if r["kind"] == "road" else 2)
    best, prev, heap = {a: 0}, {}, [(0, a)]
    while heap:
        c, node = heapq.heappop(heap)
        if node == b:
            break
        if c > best.get(node, math.inf):
            continue
        for nxt, r in graph.get(node, []):
            nc = c + cost(r)
            if nc < best.get(nxt, math.inf):
                best[nxt], prev[nxt] = nc, (node, r)
                heapq.heappush(heap, (nc, nxt))
    if b not in best:
        die(f"no route from {a} to {b}")
    legs, node = [], b
    while node != a:
        p, r = prev[node]
        legs.append((p, node, r))
        node = p
    return list(reversed(legs)), best[b]


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def emit(args, payload, text):
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(text)


def cmd_init(args):
    if world_path(args.campaign).exists() and not args.force:
        die(f"{world_path(args.campaign)} already exists. It is canon — "
            f"refusing to overwrite (use --force if you really mean it).")
    seed = args.seed if args.seed is not None else random.SystemRandom().randint(1, 10**9)
    world = new_world(args.campaign, seed, args.level, args.party_size)
    save_world(args.campaign, world)
    print(f"Created {world_path(args.campaign)} (seed {seed}).\n")
    cmd_show(args)


def cmd_show(args):
    w = load_world(args.campaign)
    dm = not args.player
    here = w["party"]["location"]
    out = [f"# {w['region']['name']} — campaign '{w['name']}', seed {w['seed']}",
           f"Day {w['clock']['day']}. Party: level {w['party']['level']}, "
           f"size {w['party']['size']}, at [{here}] {name_of(w, here)}.",
           f"Quadrants (NW, NE, SW, SE): {', '.join(w['region']['quadrants'])}\n",
           "## Settlements"]
    for s in w["settlements"].values():
        out.append(f"- [{s['id']}] {s['name']} ({s['size']}, {s['biome']}) "
                   f"@ {s['x']},{s['y']}{'' if s['detailed'] else '  — undetailed'}")
    out.append("\n## Sites")
    for d in w["sites"].values():
        extra = f" — theme {d['theme']}, +{d['level_offset']} lvl" if dm else ""
        out.append(f"- [{d['id']}] {d['name']} ({d['type']}, {d['biome']}, {d['status']}) "
                   f"@ {d['x']},{d['y']}{extra}")
    out.append("\n## Factions")
    for f in w["factions"].values():
        out.append(f"- [{f['id']}] {f['name']} ({f['type']})"
                   + (f" — goal: {f['goal']}" if dm else ""))
    emit(args, w, "\n".join(out))


def cmd_look(args):
    w = load_world(args.campaign)
    e = resolve(w, args.ref)
    changed = False
    if e["kind"] == "settlement" and not e["detailed"]:
        detail_settlement(w, e)
        changed = True
    elif e["kind"] == "site" and not e["detailed"]:
        detail_site(w, e)
        changed = True
    if changed:
        save_world(args.campaign, w)
    emit(args, e, fmt_entity(w, e, dm=not args.player))


def cmd_npc(args):
    w = load_world(args.campaign)
    if args.action == "new":
        home = resolve(w, args.at)["id"] if args.at else w["party"]["location"]
        w["npc_counter"] = w.get("npc_counter", 0) + 1
        nid = f"n-x{w['npc_counter']}"
        n = make_npc(sub_rng(w["seed"], "npc", nid), w, nid, args.role or "local", home)
        if args.name:
            n["name"] = args.name
        w["npcs"][nid] = n
        log(w, "npc", f"New NPC {nid} {n['name']} ({n['role']}) at {name_of(w, home)}.")
        save_world(args.campaign, w)
        emit(args, n, fmt_npc(w, n, dm=not args.player))
    elif args.action == "list":
        out = [fmt_npc(w, n, dm=not args.player) for n in w["npcs"].values()
               if not args.at or n["home"] == resolve(w, args.at)["id"]]
        emit(args, list(w["npcs"].values()), "\n".join(out) or "No NPCs yet.")
    else:
        die("npc action must be `new` or `list` (use `look` to view one NPC)")


def cmd_encounter(args):
    w = load_world(args.campaign)
    here = resolve(w, args.at) if args.at else resolve(w, w["party"]["location"])
    theme = args.theme or here.get("theme") or here.get("biome") or "plains"
    if theme not in MONSTERS:
        die(f"unknown theme {theme!r}; choose from: {', '.join(MONSTERS)}")
    level = args.level or w["party"]["level"]
    rng = event_rng(w, f"encounter:{here['id']}")
    enc = build_encounter(rng, theme, level, args.difficulty, w["party"]["size"])
    log(w, "encounter", f"At {here['name']}: {describe_encounter(enc)}")
    save_world(args.campaign, w)
    emit(args, enc, describe_encounter(enc) +
         "\nLook up stat blocks in your Monster Manual via candlekeep.")


def cmd_travel(args):
    w = load_world(args.campaign)
    a = resolve(w, args.origin)["id"] if args.dest else w["party"]["location"]
    b = resolve(w, args.dest or args.origin)["id"]
    legs, eff_miles = route(w, a, b)
    days = math.ceil(eff_miles / MILES_PER_DAY[args.pace])
    out = [f"Route {name_of(w, a)} -> {name_of(w, b)} at {args.pace} pace: "
           f"{days} day(s)."]
    for p, q, r in legs:
        out.append(f"  {r['kind']}: {name_of(w, p)} -> {name_of(w, q)}, {r['miles']} mi")
    payload = {"from": a, "to": b, "days": days, "legs": [r for _, _, r in legs],
               "encounters": []}
    if args.go:
        # GUESS: one check per day; encounter on d20 >= 18 on roads, >= 16 off-road.
        offroad = any(r["kind"] != "road" for _, _, r in legs)
        threshold = 16 if offroad else 18
        biome = w["sites"].get(b, w["settlements"].get(b))["biome"]
        for day in range(days):
            rng = event_rng(w, f"travel:{a}:{b}:{day}")
            roll = rng.randint(1, 20)
            if roll >= threshold:
                enc = build_encounter(rng, biome, w["party"]["level"], "moderate",
                                      w["party"]["size"])
                payload["encounters"].append({"day": w["clock"]["day"] + day, **enc})
                out.append(f"  Day {w['clock']['day'] + day}: (d20={roll}) ENCOUNTER — "
                           f"{describe_encounter(enc)}")
                log(w, "encounter", f"Travel day {w['clock']['day'] + day}: "
                    f"{describe_encounter(enc)}")
            else:
                out.append(f"  Day {w['clock']['day'] + day}: (d20={roll}) quiet")
        w["clock"]["day"] += days
        w["party"]["location"] = b
        log(w, "travel", f"Party travelled {name_of(w, a)} -> {name_of(w, b)} "
            f"({days} days).")
        save_world(args.campaign, w)
        out.append(f"Arrived day {w['clock']['day']}. Party location saved.")
    else:
        out.append("(preview only — add --go to travel, roll encounters and save)")
    emit(args, payload, "\n".join(out))


ODDS = {"certain": 90, "likely": 70, "even": 50, "unlikely": 30, "remote": 10}


def cmd_ask(args):
    w = load_world(args.campaign)
    rng = event_rng(w, "ask:" + args.question)
    roll = rng.randint(1, 100)
    target = ODDS[args.odds]
    if roll <= target:
        answer = "Yes, and..." if roll <= target // 5 else "Yes"
    else:
        answer = "No, and..." if roll > 100 - (100 - target) // 5 else "No"
    log(w, "oracle", f"Q: {args.question} [{args.odds}] -> {answer} (d100={roll})")
    if args.about:
        e = resolve(w, args.about)
        e.setdefault("notes", []).append(f"Day {w['clock']['day']}: {args.question} -> {answer}")
    save_world(args.campaign, w)
    emit(args, {"question": args.question, "odds": args.odds, "roll": roll,
                "answer": answer}, f"{answer}  (d100={roll} vs {target}) — recorded as canon.")


def cmd_set(args):
    w = load_world(args.campaign)
    if args.ref == "party":
        e = w["party"]
    elif args.ref == "clock":
        e = w["clock"]
    else:
        e = resolve(w, args.ref)
    if args.field in ("id", "kind"):
        die("id and kind cannot be changed")
    path = args.field.split(".")
    target = e
    for key in path[:-1]:
        if isinstance(target, list):
            target = next(x for x in target if x.get("id") == key)
        else:
            target = target[key]
    value = args.value
    try:
        value = json.loads(value)
    except json.JSONDecodeError:
        pass
    old = target.get(path[-1]) if isinstance(target, dict) else None
    target[path[-1]] = value
    log(w, "set", f"{args.ref}.{args.field}: {old!r} -> {value!r}")
    save_world(args.campaign, w)
    print(f"{args.ref}.{args.field} = {value!r}  (was {old!r})")


def cmd_note(args):
    w = load_world(args.campaign)
    e = resolve(w, args.ref)
    e.setdefault("notes", []).append(f"Day {w['clock']['day']}: {args.text}")
    log(w, "note", f"{e['id']}: {args.text}")
    save_world(args.campaign, w)
    print(f"Noted on [{e['id']}] {e['name']}.")


def cmd_log(args):
    w = load_world(args.campaign)
    entries = w["log"][-args.last:]
    emit(args, entries, "\n".join(f"day {x['day']:>3} {x['kind']:<9} {x['text']}"
                                  for x in entries))


def main(argv=None):
    p = argparse.ArgumentParser(prog="worldgen", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help):
        sp = sub.add_parser(name, help=help)
        sp.add_argument("campaign")
        sp.add_argument("--json", action="store_true", help="raw JSON output")
        sp.add_argument("--player", action="store_true",
                        help="hide DM-only secrets (safe to read aloud)")
        sp.set_defaults(fn=fn)
        return sp

    sp = add("init", cmd_init, "create a new world for a campaign")
    sp.add_argument("--seed", type=int)
    sp.add_argument("--level", type=int, default=1)
    sp.add_argument("--party-size", type=int, default=2,
                    help="characters for encounter budgets (PC + sidekick = 2)")
    sp.add_argument("--force", action="store_true")

    add("show", cmd_show, "region overview")

    sp = add("look", cmd_look, "show a place/NPC/faction; details it on first look")
    sp.add_argument("ref", help="id (s1, d3, f2, n-s1-2) or part of a name")

    sp = add("npc", cmd_npc, "create or list NPCs")
    sp.add_argument("action", choices=["new", "list"])
    sp.add_argument("--at", help="home location (default: party location)")
    sp.add_argument("--role")
    sp.add_argument("--name", help="use this name instead of a generated one")

    sp = add("encounter", cmd_encounter, "build a 2024-budget encounter here")
    sp.add_argument("--at")
    sp.add_argument("--theme", help=f"one of: {', '.join(MONSTERS)}")
    sp.add_argument("--difficulty", choices=DIFFICULTIES, default="moderate")
    sp.add_argument("--level", type=int)

    sp = add("travel", cmd_travel, "plan or make a journey")
    sp.add_argument("origin", help="destination, or origin if a second place is given")
    sp.add_argument("dest", nargs="?")
    sp.add_argument("--pace", choices=list(MILES_PER_DAY), default="normal")
    sp.add_argument("--go", action="store_true", help="travel: roll, advance clock, save")

    sp = add("ask", cmd_ask, "yes/no oracle for facts the world doesn't yet hold")
    sp.add_argument("question")
    sp.add_argument("--odds", choices=list(ODDS), default="even")
    sp.add_argument("--about", help="attach the answer as a note on this entity")

    sp = add("set", cmd_set, "change a saved fact (status, attitude, party.level...)")
    sp.add_argument("ref", help="entity, or `party` / `clock`")
    sp.add_argument("field", help="field name; dotted for nested (rooms.d3-r2.cleared)")
    sp.add_argument("value", help="new value (JSON literals like true/3 are parsed)")

    sp = add("note", cmd_note, "attach a dated note to an entity")
    sp.add_argument("ref")
    sp.add_argument("text")

    sp = add("log", cmd_log, "recent world history")
    sp.add_argument("--last", type=int, default=30)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
