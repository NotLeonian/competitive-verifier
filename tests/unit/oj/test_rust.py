import pathlib

import pytest
from pytest_mock import MockerFixture

from competitive_verifier.oj.languages import OjVerifyRustConfig, RustLanguage, rust


@pytest.mark.allow_mkdir
@pytest.mark.parametrize(
    ("source_name", "build_directory"),
    [("main.rs", None), ("main with spaces.rs", "other-build-dir")],
)
@pytest.mark.parametrize(
    ("kind", "name", "dep_info_path"),
    [
        ("bin", "example", "deps/example-123.d"),
        ("bin", "example", "build/pkg/123/out/example-123.d"),
        ("example", "my-example", "examples/my_example-123.d"),
        ("example", "my-example", "build/pkg/123/out/my_example-123.d"),
        (
            "custom-build",
            "build-script-build",
            "build/pkg-123/build_script_build-123.d",
        ),
        (
            "custom-build",
            "build-script-build",
            "build/pkg/123/out/build_script_build.d",
        ),
    ],
)
def test_list_dependencies_with_escaped_spaces(
    testtemp: pathlib.Path,
    mocker: MockerFixture,
    source_name: str,
    build_directory: str | None,
    kind: str,
    name: str,
    dep_info_path: str,
):
    source = testtemp / source_name
    dependency = testtemp / "module with spaces.rs"
    source.touch()
    dependency.touch()
    dep_info = testtemp / (build_directory or "target") / "debug" / dep_info_path
    dep_info.parent.mkdir(parents=True)
    escaped_source = source_name.replace(" ", r"\ ")
    dep_info.write_text(
        f"{dep_info.relative_to(testtemp).as_posix()}: {escaped_source} module\\ with\\ spaces.rs\n",
        encoding="utf-8",
    )
    mocker.patch.object(rust, "_cargo_checked_workspaces", {testtemp})
    mocker.patch.object(rust, "_related_source_files_by_workspace", {})

    metadata: dict[str, object] = {
        "workspace_root": str(testtemp),
        "target_directory": str(testtemp / "target"),
        "workspace_members": ["example"],
        "resolve": {"nodes": [{"id": "example", "deps": []}]},
        "packages": [
            {
                "id": "example",
                "targets": [{"name": name, "kind": [kind], "src_path": str(source)}],
            }
        ],
    }
    if build_directory:
        metadata["build_directory"] = str(testtemp / build_directory)
    mocker.patch.object(rust, "_cargo_metadata", return_value=metadata)

    language = RustLanguage(config=OjVerifyRustConfig())
    assert language.list_dependencies(source, basedir=testtemp) == sorted(
        [source, dependency]
    )
