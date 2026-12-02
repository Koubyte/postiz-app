import pytest
from catalog_review_selection import review_candidates


def instrument(handle="yamaha-ydp-145-black", **updates):
    return {
        "id": handle, "name": "Yamaha | YDP-145 | Noir mat", "categorySlug": "pianos-claviers",
        "subcategory": "Pianos Numériques Meubles", "brand": "Yamaha", "description": "Piano meuble.",
        "stockStatus": "instock", "stockQuantity": 1, "image": "https://media.planetelaser.fr/145.jpg",
        "isActive": True, **updates,
    }


def speaker(**updates):
    return instrument("mackie-cr3", **{
        "brand": "Mackie", "categorySlug": "mixage", "subcategory": "Monitoring Studio",
        "name": "Mackie | CR3", "description": "Paire d’enceintes actives de monitoring.",
        **updates,
    })


def test_collect_published_including_supplier_or_preorder_without_claiming_physical_stock():
    local, supplier, pending = review_candidates([
        instrument("a-local"),
        instrument("b-supplier", stockStatus="supplier", stockQuantity=12),
        instrument("c-pending", stockStatus="onorder", stockQuantity=0),
        instrument("discontinued", isDiscontinued=True),
        instrument("draft", isActive=False),
    ])
    assert local["available"] is True and local["stock_quantity"] == 1
    assert (supplier["available"], pending["available"]) == (False, False)
    assert supplier["stock_quantity"] == 0
    assert local["id"] == "a-local" and local["url"].endswith("/instruments/pianos-claviers/a-local")


@pytest.mark.parametrize("quantity", [None, 0, -4, True, float("nan")])
def test_unconfirmed_or_empty_physical_quantity_is_ineligible_for_daily_quota(quantity):
    assert not review_candidates([instrument(stockQuantity=quantity)])[0]["available"]


def test_only_genuine_family_members_are_selected():
    products = [
        instrument("a", subcategory="Accessoires Claviers"),
        instrument("b", subcategory="Claviers Maîtres"), instrument("c", subcategory="Méthodes Piano"),
        instrument("d", categorySlug="guitares-basses", subcategory="Guitares Électriques",
                   name="Stagg | S300", brand="Stagg", description="Guitare électrique"),
        instrument("e", categorySlug="guitares-basses", subcategory="Guitares Électro-acoustiques",
                   name="Stagg | SA40BASS ACE-N", description="Basse électro-acoustique"),
        instrument("f", name="Yamaha | LP-1", description="Pédale pour piano"),
    ]
    assert [row["id"] for row in review_candidates(products)] == ["d"]


@pytest.mark.parametrize("product", [
    speaker(name="Mackie | CR3 (la paire)", description="Moniteurs compacts"),
    speaker(name="Mackie | CR3", description="Paire de moniteurs de studio"),
    speaker(name="Mackie | CR3", description="Moniteurs de studio", specs=["Set de 2 moniteurs actifs"]),
])
def test_packaging_requires_explicit_evidence_for_pair(product):
    row, = review_candidates([product])
    assert row["kind"] == "speaker_pair" and row["url"].endswith("/sono-light/mixage/mackie-cr3")


@pytest.mark.parametrize("product", [
    speaker(name="PA 12", description="Enceinte amplifiée", stockQuantity=2),
    speaker(name="PA 12 (la paire)", description="Enceinte vendue à l’unité"),
    speaker(name="Focal | Alpha", description="Branchez une paire d’enceintes pour la stéréo."),
    speaker(name="EV | Support (la paire)", description="Accessoire de studio."),
    speaker(name="MS 12", description="Paire de pieds pour enceintes", subcategory="Accessoires Enceintes"),
    speaker(name="MS 12 + sub", description="Paire d'enceintes avec caisson"),
    speaker(name="Gemini | ES-210MX", description="Système amplifié avec console", specs=["2 enceintes + console"]),
])
def test_exclude_single_units_accessories_and_mixed_pa_sets(product):
    assert not review_candidates([product])


def test_merge_finishes_but_preserve_size_handedness_generation_and_electronics():
    rows = review_candidates([
        instrument("a"), instrument("b", name="YAMAHA | YDP-145 | Blanc"),
        instrument("c", name="Yamaha | YDP-145 | Blanc Gaucher"),
        instrument("d", name="Yamaha | YDP-165 | Blanc"),
        instrument("e", name="Yamaha | YDP-145 | Blanc 3/4"),
        instrument("f", name="Yamaha | YDP-145 | Blanc HSS"),
    ])
    keys = [r["group_key"] for r in rows]
    assert keys[0] == keys[1]
    assert len(set(keys)) == 5


def test_verified_ibanez_finishes_stay_together_with_supplier_naming_changes():
    handles = ["ibanez-gio-grx70qa-transparent-black-burst", "ibanez-grx70qa-gio-transparent-blue-burst",
               "ibanez-grx70qa-sb-gio", "ibanez-grx70qa-tvt-gio", "ibanez-grx70qal-tbb-transparent-blue-burst"]
    rows = review_candidates([instrument(handle, categorySlug="guitares-basses", subcategory="Guitares Électriques",
                                        name=handle, brand="Ibanez") for handle in handles])
    assert len({r["group_key"] for r in rows[:4]}) == 1
    assert rows[-1]["group_key"] != rows[0]["group_key"]
