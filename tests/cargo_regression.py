"""Exercise real Cargo harness outcomes in a credential-free verification workspace."""

import hashlib
import os
from pathlib import Path
from unittest import skipUnless

from tests.workspace import WorkspaceTest
from workflows.pipeline import frozen_cargo_inputs, run_regression
from workflows.plans import ProjectBinding


@skipUnless(
    (Path.home() / ".cargo/bin/rustup").is_file() or Path("/usr/bin/cargo").is_file(),
    "Cargo required",
)
class CargoRegressionTests(WorkspaceTest):
    def test_original_cases_fail_then_pass_and_compile_errors_have_no_receipt(self):
        test, source = Path("tests/arithmetic.rs"), Path("src/lib.rs")
        pinned = {
            Path(
                "Cargo.toml"
            ): b'[package]\nname="calc"\nversion="0.1.0"\nedition="2021"\n',
            Path(
                "Cargo.lock"
            ): b'version = 3\n[[package]]\nname = "calc"\nversion = "0.1.0"\n',
            Path(
                "tests/checks/body.rs"
            ): b"#[test] fn sum() { assert_eq!(calc::value(), 3); }\n",
        }
        test_body = b'#[path="checks/body.rs"] mod checks;\n'
        for body, expected, failed in (
            (b"pub fn value()->u8 {2}", 101, ["checks::sum"]),
            (b"pub fn value()->u8 {3}", 0, []),
            (b"pub fn value()->u8 {bogus}", 101, None),
        ):
            output, valid, cases = run_regression(
                {source: body, test: test_body}, test, self.root, 30, pinned
            )
            self.assertEqual(
                output.returncode, expected, output.stderr_path.read_text()
            )
            self.assertEqual(valid, failed is not None)
            self.assertEqual(cases["failed"] if cases else None, failed)
        for body in (b"", b"#[test] #[ignore] fn unused() {}"):
            out, valid, cases = run_regression(
                {source: b"", test: body}, test, self.root, 30, pinned
            )
            self.assertEqual(out.returncode, 0)
            self.assertFalse(valid)
            self.assertIsNone(cases)

    def test_pinned_files_are_separate_from_worker_sources(self):
        source, test = Path("src/lib.rs"), Path("tests/calc.rs")
        build = {
            "Cargo.toml": b"manifest",
            "Cargo.lock": b"lock",
            str(test): b"target",
            "tests/body.rs": b"module",
        }
        hashes = {
            name: hashlib.sha256(data).hexdigest() for name, data in build.items()
        }
        for name, data in build.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            _ = path.write_bytes(data)
        cfg = ProjectBinding(
            project_id="fixture",
            project=self.root,
            source_files=[source],
            test_file=test,
            worker_path=os.defpath,
            cargo_inputs=hashes,
        )
        cfg.validate_paths()
        self.assertEqual(cfg.files(), [source, test, Path("tests/body.rs")])
        self.assertEqual(
            frozen_cargo_inputs(self.root, hashes, [source], test)[Path("Cargo.lock")],
            b"lock",
        )
        _ = (self.root / "Cargo.lock").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Cargo.lock"):
            _ = frozen_cargo_inputs(self.root, hashes, [source], test)
        for path in (str(source), "../outside", ".cargo/config.toml"):
            invalid = cfg.model_copy(
                update={"cargo_inputs": {**hashes, path: "0" * 64}}
            )
            with self.assertRaises(ValueError):
                invalid.validate_paths()
        legacy = cfg.model_copy(update={"cargo_inputs": {}})
        self.assertNotIn("cargo_inputs", legacy.model_dump(mode="json"))
