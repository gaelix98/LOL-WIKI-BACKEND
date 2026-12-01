from lolwiki.game_formulas import Spell, breakpoints, fnv1a, resolve_tooltip

VALUES = {"BaseDamage": [0, 10, 20, 30, 40, 50, 60], "APRatio": [0.5] * 7, "Duration": [2.0] * 7,
          "MaxHPBase": [0, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07], "PerAD": [0.00035] * 7}


def calc(*parts, **extra):
    return {"__type": "GameCalculation", "mFormulaParts": list(parts), **extra}


CALCS = {
    "TotalDamage": calc({"__type": "NamedDataValueCalculationPart", "mDataValue": "BaseDamage"},
                        {"__type": "StatByNamedDataValueCalculationPart", "mDataValue": "APRatio"},
                        {"__type": "StatByCoefficientCalculationPart", "mStat": 2, "mStatFormula": 2,
                         "mCoefficient": 0.2}),
    "MaxHPDamage": calc({"__type": "NamedDataValueCalculationPart", "mDataValue": "MaxHPBase"},
                        {"__type": "StatByNamedDataValueCalculationPart", "mStat": 2, "mStatFormula": 2,
                         "mDataValue": "PerAD"}, mDisplayAsPercent=True),
    "Shield": calc({"__type": "ByCharLevelInterpolationCalculationPart", "mStartValue": 50, "mEndValue": 220}),
    "Doubled": {"__type": "GameCalculationModified", "mModifiedGameCalculation": "TotalDamage",
                "mMultiplier": {"__type": "NumberCalculationPart", "mNumber": 2}},
    fnv1a("HiddenName"): calc({"__type": "NumberCalculationPart", "mNumber": 7}),
    "Odd": calc({"__type": "SomeFuturePart"}),
    "Unknown stat": calc({"__type": "StatByCoefficientCalculationPart", "mStat": 9, "mCoefficient": 1}),
    "HealthShield": calc({"__type": "StatByCoefficientCalculationPart", "mStat": 12, "mCoefficient": 0.05},
                         {"__type": "StatByCoefficientCalculationPart", "mStat": 12, "mStatFormula": 2,
                          "mCoefficient": 0.1}),
}


def spell():
    return Spell(VALUES, CALCS)


def test_calculations_render_like_client_tooltips():
    s = spell()
    assert s.resolve("TotalDamage", 5) == "10 / 20 / 30 / 40 / 50 (+ 50% AP) (+ 20% bonus AD)"
    assert s.resolve("maxhpdamage", 5) == "2 / 3 / 4 / 5 / 6% (+ 3.5% per 100 bonus AD)"
    assert s.resolve("Shield", 5) == "50 – 220 (based on level)"
    assert s.resolve("Doubled", 3) == "20 / 40 / 60 (+ 100% AP) (+ 40% bonus AD)"
    assert s.resolve("duration", 5) == "2"
    assert s.resolve("APRatio*100", 5) == "50"
    assert s.resolve("HiddenName", 5) == "7"  # unnamed bin keys are FNV-1a hashes
    # Stat 12 is maximum health in current client data (names like MaxHealthRatio use it).
    assert s.resolve("HealthShield", 5) == "5% maximum health (+ 10% bonus health)"


def test_unknown_parts_and_names_stay_unresolved():
    text, values, missing = resolve_tooltip(
        "Deals {{ TotalDamage }} for {{ Duration }}s. {{ Odd }} {{ Unknown stat }} {{ nothing }}"
        "{{ spellmodifierdescriptionappend }}", spell(), 3)
    assert text == ("Deals 10 / 20 / 30 (+ 50% AP) (+ 20% bonus AD) for 2s. {{ Odd }} {{ Unknown stat }} "
                    "{{ nothing }}")
    assert values == {"TotalDamage": "10 / 20 / 30 (+ 50% AP) (+ 20% bonus AD)", "Duration": "2"}
    assert missing == ["Odd", "Unknown stat", "nothing"]


def test_sibling_spell_references_and_breakpoints():
    siblings = {}
    siblings["mini"] = Spell({"MiniDamage": [0, 5, 6, 7, 8, 9, 10]}, {}, siblings=siblings)
    main = Spell({}, {}, siblings=siblings)
    assert main.resolve("spell.Mini:MiniDamage", 5) == "5 / 6 / 7 / 8 / 9"
    part = {"mLevel1Value": 10, "mInitialBonusPerLevel": 1,
            "mBreakpoints": [{"mLevel": 9, "mBonusPerLevelAtAndAfter": 2}, {"mLevel": 16, "mAdditionalBonusAtThisLevel": 5}]}
    # Levels 2-8 add 1 each (7), 9-15 add 2 each (14), level 16 adds 5 and resets the per-level bonus.
    assert breakpoints(part) == (10.0, 36.0)
