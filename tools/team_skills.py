"""Materialize the selected project identity and skills in a dedicated runtime."""

from pathlib import Path

from core.team_policy import Engine

ROOT = Path(__file__).resolve().parents[1]
MASTER = ("multi-agent", "project-management", "safety-policy")


def install(
    root: Path, engine: Engine | None = None, *, operator: bool = False
) -> list[str]:
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    if root.is_symlink():
        raise ValueError("Select a dedicated profile directory")
    root.chmod(0o700)
    names = (
        MASTER
        if engine is None
        else (
            engine + "-worker",
            *(("browser-use", "computer-use") if operator else ()),
        )
    )
    directory = (
        root / "skills"
        if engine is None or engine == "gemini"
        else root
        / {"claude": ".claude", "codex": ".agents"}[engine]
        / "skills"
    )
    for name in names:
        file = directory / name / "SKILL.md"
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        content = (ROOT / "skills" / name / "SKILL.md").read_bytes()
        if file.exists() and file.read_bytes() != content:
            raise ValueError("Dedicated skill already contains user changes: " + name)
        if not file.exists():
            _ = file.write_bytes(content)
    if engine is None:
        identity = root / "SOUL.md"
        body = (ROOT / "config/TEAM_SOUL.md").read_bytes()
        if identity.exists() and identity.read_bytes() != body:
            raise ValueError("Existing supervisor identity differs")
        if not identity.exists():
            _ = identity.write_bytes(body)
    return list(names)


def main() -> None:
    import argparse

    from core.team_policy import Management

    class Args(argparse.Namespace):
        policy: Path = Path()
        master_home: Path = Path()

    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--policy", type=Path, required=True)
    _ = parser.add_argument("--master-home", type=Path, required=True)
    args = parser.parse_args(namespace=Args())
    policy = Management.model_validate_json(args.policy.read_bytes())
    print("Hermes", *install(args.master_home))
    for name, agent in policy.agents.items():
        print(
            name, *install(agent.home, agent.engine, operator="operator" in agent.roles)
        )


if __name__ == "__main__":
    main()
