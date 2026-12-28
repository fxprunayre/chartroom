from chartroom import textfix, vocab
from chartroom.links import Link, choose_data_source, classify


def test_double_encoded_text_is_repaired():
    assert textfix.fix("mer MÃ©diterranÃ©e occidentale") == "mer Méditerranée occidentale"
    assert textfix.fix("rÃ©gions mÃ©tropolitaines") == "régions métropolitaines"
    # encoded three times (seaports WFS)
    assert textfix.fix("BÃƒÂ©cancour") == "Bécancour"
    assert textfix.fix("Port DiÃƒÂ©lette (Flamanville/TrÃƒÂ©auville)") == "Port Diélette (Flamanville/Tréauville)"


def test_correct_text_is_left_alone():
    for s in ("golfe de Gascogne", "Méditerranée", "Côtes de la Manche", "", None):
        assert textfix.fix(s) == s


def test_link_classification_on_sextant_variants():
    k = lambda **kw: classify(Link(**{"href": "https://x.org/a", **kw})).kind
    assert k(protocol="OGC:WFS") == "wfs"
    assert k(protocol="OGC Web Feature Service") == "wfs"
    assert k(protocol="WWW:LINK-1.0-http--link", function="download") == "download"
    assert k(protocol="FILE", href="file:///home/sextant/data/x.shp") == "internal"
    assert k(protocol="DOI", href="https://doi.org/10.17600/18001914") == "doi"
    assert k(protocol="WWW:OPENDAP") == "later"


def test_download_preferred_to_wfs_and_gpkg_to_shp():
    links = [classify(Link(protocol="OGC:WFS", href="https://s/wfs", name="layer")),
             classify(Link(protocol="WWW:LINK", function="download", href="https://s/x-shp.zip")),
             classify(Link(protocol="WWW:LINK", function="download", href="https://s/x-gpkg.zip"))]
    assert choose_data_source(links).href == "https://s/x-gpkg.zip"
    assert choose_data_source(links[:1]).kind == "wfs"


def test_cruise_title_and_ship_label_normalization():
    m = vocab._TITLE.match("MOMARSAT2022 cruise,Pourquoi pas ? R/V")
    assert (m["cruise"], m["ship"]) == ("MOMARSAT2022", "Pourquoi pas ?")
    assert vocab.norm_label("Le Suroît") == vocab.norm_label("Suroit")
    assert vocab.norm_label("L'Atalante") == "atalante"


def test_overviews_normalize():
    from chartroom import overviews
    raw = [{"url": "http://example.org/a.PNG", "nameObject": {"default": "a.PNG"}},
           {"url": "", "data": "data:image/png;base64, aGVsbG8=", "nameObject": {"default": "Shaded relief"}},
           {"url": "https://example.org/b.jpg"}]
    out = overviews.normalize(raw, fetch=lambda u: b"img" if u == "https://example.org/a.PNG" else None)
    assert out[0]["href"] == "https://example.org/a.PNG" and out[0]["title"] is None  # upgraded; a file name is no title
    assert out[0]["size"] == 3 and len(out[0]["sha256"]) == 64
    assert out[1]["type"] == "image/png" and out[1]["title"] == "Shaded relief" and out[1]["size"] == 5
    assert out[2]["href"] == "https://example.org/b.jpg" and "size" not in out[2]


def test_short_base_tells_siblings_apart():
    from chartroom.ingest import short_base
    assert short_base("Benthic video (human based) annotation data from DCE 2015 cruise") == "benthic_video_human_dce_2015"
    assert short_base("Benthic video (human based) annotation data from IBTS 2014 cruise") == "benthic_video_human_ibts_2014"
    assert short_base("Short title") == "short_title"


def test_kind_names_from_distinguishing_words(tmp_path):
    from chartroom.ingest import _kind_names
    dives = ["158-01", "159-02"]
    g = lambda pattern: [tmp_path / d / pattern.format(n=i) for i, d in enumerate(dives)]
    groups = [g("DCE_PAG{n}_1509_CAM1_cut_EcologicalExport.csv"), g("DCE_PAG{n}_1509_CAM1_cut_dive_density.csv"),
              g("DCE_PAG{n}_nav.txt"), [tmp_path / d / f"14{i}-dce-1{i}-fi35.csv" for i, d in enumerate(dives)]]
    headers = [["Taxon"], ["Taxon"], ["DATE"], ["video_annotation_label_id", "label_id"]]
    assert _kind_names(groups, headers) == ["ecologicalexport", "dive_density", "nav", "video_annotation_label"]


def test_text_precision(tmp_path):
    from chartroom.raster import text_precision
    p = tmp_path / "g.asc"
    p.write_text("ncols 3\nnrows 2\nxllcorner 0\nyllcorner 0\ncellsize 1\nnodata_value -9999\n"
                 + "1.25 2.5 -9999\n" * 2000)
    assert text_precision(p) == 2
    assert text_precision(tmp_path / "x.tif") is None


def test_original_policy(tmp_path):
    from chartroom.config import Settings
    (tmp_path / "chartroom.toml").write_text('[originals]\ndefault = "keep"\n".asc" = "reference"\n')
    s = Settings(root=tmp_path)
    assert s.original_policy("a.ASC") == "reference" and s.original_policy("b.gpkg") == "keep"
    # a zip with no rule follows its members when they agree
    assert s.original_policy("lines.zip", ["l1.asc", "l2.asc"]) == "reference"
    assert s.original_policy("mixed.zip", ["l1.asc", "readme.txt"]) == "keep"


def test_sld_rules_survive_mapserver_truncation():
    from chartroom import srcstyle
    sld = """<StyledLayerDescriptor><NamedLayer><UserStyle><FeatureTypeStyle>
<Rule><Name>A1 : Rock</Name><ogc:Filter><ogc:PropertyIsEqualTo><ogc:PropertyName>EUNIS</ogc:PropertyName><ogc:Literal>A1 : Rock</ogc:Literal></ogc:PropertyIsEqualTo></ogc:Filter>
<PolygonSymbolizer><Fill><CssParameter name="fill">#666666</CssParameter></Fill></PolygonSymbolizer></Rule>
<Rule><Name>A4.26 : Long</Name><ogc:Filter><ogc:PropertyIsEqualTo><ogc:PropertyName>EUNIS</ogc:PropertyName><ogc:Literal>A4.26 : Long &amp; cut</ogc:Literal></ogc:PropertyIsEq</ogc:Filter>
<PolygonSymbolizer><Fill><CssParameter name="fill">#FF00AA</CssParameter></Fill></PolygonSymbolizer></Rule>
<Rule><Name>deep</Name><ogc:Filter><ogc:PropertyIsGreaterThan><ogc:PropertyName>depth</ogc:PropertyName><ogc:Literal>10</ogc:Literal></ogc:PropertyIsGreaterThan></ogc:Filter>
<LineSymbolizer><Stroke><CssParameter name="stroke">#000000</CssParameter></Stroke></LineSymbolizer></Rule>
</FeatureTypeStyle></UserStyle></NamedLayer></StyledLayerDescriptor>"""
    rules = srcstyle.parse(sld)
    assert [(r["property"], r["value"], r["color"], r["simple"]) for r in rules] == [
        ("EUNIS", "A1 : Rock", "#666666", True), ("EUNIS", "A4.26 : Long & cut", "#ff00aa", True),
        (None, None, "#000000", False)]  # only equality rules are read as categories
    assert srcstyle._code("A5.23 : Infralittoral fine sands") == srcstyle._code("A5.23  : x") == "A5.23"


def test_code_page_text_repaired():
    from chartroom import textfix
    assert textfix.fix("Rivi\x8are de Noyalo") == "Rivière de Noyalo"  # DOS code page 850
    assert textfix.fix("Phillipe F\x82ra") == "Phillipe Féra"
    assert textfix.fix("l\x92eau") == "l’eau"  # Windows-1252 apostrophe
    assert textfix.fix("Le Bélon") == "Le Bélon"


def test_download_must_look_like_the_record():
    from chartroom.links import Link, choose_data_source
    gebco = "The GEBCO_2020 Grid - A continuous terrain model of the global oceans and land"
    ibcso = Link(protocol="WWW:DOWNLOAD", href="https://hs.pangaea.de/Maps/bathy/IBCSO_v1/IBCSO_background.zip",
                 name="IBCSO RGB-map rasterlayer in low resolution (GeoTiFF, 30Mb)", kind="download", fmt="geotiff")
    refused = []
    assert choose_data_source([ibcso], title=gebco, refused=refused) is None and refused == [ibcso]
    own = Link(protocol="WWW:DOWNLOAD", href="https://www.seanoe.org/data/01080/119166/data/133309.zip",
               name="Processed data", kind="download", fmt="csv")
    assert choose_data_source([own], title="Benthic video annotation data", record_id="seanoe:119166") is own
    by_hand = Link(protocol="WWW:DOWNLOAD", href="https://example.org/x.zip", kind="download", fmt="geotiff", extra={"by_hand": True})
    assert choose_data_source([ibcso, by_hand], title=gebco) is by_hand


def test_path_id():
    from chartroom.lake import path_id
    assert path_id("29178d9d-c668-41c3-8833-9ebd09e4f779") == "29178d9d-c668-41c3-8833-9ebd09e4f779"
    assert path_id("ifremer.fr/98803") == "ifremer.fr~2F98803"
    assert path_id("a b:é") == "a~20b~3A~C3~A9"


def test_overviews_reuse_known_images():
    from chartroom import overviews
    fetched = []
    fetch = lambda url: fetched.append(url) or b"png"
    known = [{"href": "https://x.org/a.png", "size": 7, "sha256": "abc"}]
    raw = [{"url": "http://x.org/a.png"}, {"url": "https://x.org/b.png"}]
    items = overviews.normalize(raw, fetch, known=known)
    assert items[0]["href"] == "https://x.org/a.png" and items[0]["size"] == 7  # upgraded link reused, not fetched
    assert fetched == ["https://x.org/b.png"] and items[1]["size"] == 3
