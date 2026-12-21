"""ARCH-DEP-003 regression: uniform secure XML parsing across manifest sites."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from batho.modules.dependency import manifest_parser as mp
from batho.modules.dependency.manifest_parser import ManifestParser

_MP_PATH = Path(mp.__file__)

_XXE_CSProj = """<?xml version="1.0"?>
<!DOCTYPE project [<!ENTITY xxe "boom">]>
<Project>
  <PropertyGroup>
    <AssemblyName>&xxe;</AssemblyName>
    <Version>1.0</Version>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Evil.Package" Version="1.0" />
  </ItemGroup>
</Project>
"""

_XXE_POM = """<?xml version="1.0"?>
<!DOCTYPE project [<!ENTITY xxe "boom">]>
<project>
  <artifactId>&xxe;</artifactId>
  <dependencies>
    <dependency>
      <groupId>evil</groupId>
      <artifactId>payload</artifactId>
      <version>1.0</version>
    </dependency>
  </dependencies>
</project>
"""

_BILLION_LAUGHS_XML = """<?xml version="1.0"?>
<!DOCTYPE lolz [
  <!ENTITY lol "lol">
  <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
  <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
]>
<project>
  <artifactId>&lol3;</artifactId>
  <dependencies>
    <dependency>
      <groupId>evil</groupId>
      <artifactId>laughs</artifactId>
      <version>1.0</version>
    </dependency>
  </dependencies>
</project>
"""

_VALID_CSPROJ = """<Project>
  <PropertyGroup>
    <AssemblyName>GoodProject</AssemblyName>
    <Version>2.0.0</Version>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Newtonsoft.Json" Version="13.0.3" />
  </ItemGroup>
</Project>
"""

_VALID_POM = """<project>
  <artifactId>good-project</artifactId>
  <version>3.0.0</version>
  <dependencies>
    <dependency>
      <groupId>org.slf4j</groupId>
      <artifactId>slf4j-api</artifactId>
      <version>2.0.9</version>
    </dependency>
  </dependencies>
</project>
"""


@pytest.mark.parametrize("filename", ["evil.csproj", "pom.xml"])
@pytest.mark.parametrize("payload", [_XXE_CSProj, _XXE_POM, _BILLION_LAUGHS_XML])
def test_arch_dep_003_entity_payloads_rejected_uniformly(
    tmp_path: Path, filename: str, payload: str
) -> None:
    (tmp_path / filename).write_text(payload, encoding="utf-8")
    parser = ManifestParser(workspace_config={})

    assert parser.parse_manifests(tmp_path, config={}) == []
    assert (
        ManifestParser.detect_project_metadata(tmp_path, config={}) is None
    )
    assert (
        ManifestParser.detect_workspace_manifests(tmp_path, config={}) == []
    )
    assert (
        ManifestParser._parse_csproj_metadata(tmp_path / filename) is None
        and ManifestParser._parse_maven_metadata(tmp_path / filename) is None
    )


def test_arch_dep_003_well_formed_xml_still_parses(tmp_path: Path) -> None:
    (tmp_path / "good.csproj").write_text(_VALID_CSPROJ, encoding="utf-8")
    (tmp_path / "pom.xml").write_text(_VALID_POM, encoding="utf-8")
    parser = ManifestParser(workspace_config={})
    deps = parser.parse_manifests(tmp_path, config={})
    by_manager = {(d.manager.value, d.name, d.version_spec) for d in deps}
    assert ("nuget", "Newtonsoft.Json", "13.0.3") in by_manager
    assert ("maven", "org.slf4j:slf4j-api", "2.0.9") in by_manager

    manifests = ManifestParser.detect_workspace_manifests(tmp_path, config={})
    metas = {(meta.manager.value, meta.name, meta.version) for _path, meta in manifests}
    assert ("nuget", "GoodProject", "2.0.0") in metas
    assert ("maven", "good-project", "3.0.0") in metas


def test_arch_dep_003_single_xml_helper_used_everywhere() -> None:
    source = _MP_PATH.read_text(encoding="utf-8")
    assert source.count("_parse_xml_safe(path)") == 4
    assert source.count("ET.parse(") == 1
    assert source.count("from defusedxml.ElementTree import parse") == 1

    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) or isinstance(node, ast.AsyncFunctionDef):
            for child in ast.walk(node):
                if isinstance(child, ast.ImportFrom) and child.module == "defusedxml.ElementTree":
                    raise AssertionError(
                        f"function-local defusedxml import at line {child.lineno}"
                    )


@pytest.mark.parametrize(
    ("filename", "content", "manager", "name", "version"),
    [
        (
            "pyproject.toml",
            '[project]\nname = "fallback-py"\nversion = "1.2.0"\nbroken = [\n',
            "pip",
            "fallback-py",
            "1.2.0",
        ),
        (
            "Cargo.toml",
            '[package]\nname = "fallback-rs"\nversion = "0.4.0"\nbroken = [\n',
            "cargo",
            "fallback-rs",
            "0.4.0",
        ),
    ],
)
def test_arch_dep_003_shared_toml_fallback_helper(
    tmp_path: Path,
    filename: str,
    content: str,
    manager: str,
    name: str,
    version: str,
) -> None:
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    meta = ManifestParser._parse_metadata_for(path)
    assert meta is not None
    assert (meta.manager.value, meta.name, meta.version) == (manager, name, version)

    source = _MP_PATH.read_text(encoding="utf-8")
    assert source.count("_toml_metadata_fallback(") == 3
