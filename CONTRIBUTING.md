# Contributing

Thanks for your interest. This is a small personal project for an Ambient Weather station that uploads in the Weather Underground format, run in Docker on a Synology NAS. Bug reports and small, focused pull requests are welcome. Larger changes may not fit the project, so please open an issue to discuss them first.

## Reporting problems

- **Security problems:** do not open an issue. Follow [SECURITY.md](SECURITY.md).
- **Bugs and ideas:** open an issue using one of the templates. Never paste your `config/.env`, station keys, API keys, or a raw upload URL (it contains the station password).

## Making a change

1. Fork the repository and create a branch from `main`.
2. Set up a Python 3.15 environment and install the locked tools:

   ```
   pip install --require-hashes -r requirements-dev.txt
   ```

3. Make the change. New source files need the GPL-3.0 header; `python scripts/check_headers.py --fix` adds it.
4. Run the same checks as CI:

   ```
   ruff check .
   mypy
   python -m pytest -q
   ```

5. Open a pull request against `main` that describes what changed and how you tested it. Every change to `main` goes through a pull request, and CI (`test`, `ui`, `images`) must pass. Workflows on pull requests from forks run after a maintainer approves them.

## Guidelines

- Keep pull requests small and on one topic.
- Add or update tests for behaviour you change.
- Dependencies: edit `requirements.in` or `requirements-dev.in` and regenerate the hashed lock files with `pip-compile` (the command is in each lock file's header).
- Use the `TEST` station (`python -m weather_common.testdata`) for screenshots and examples, never real station data.

## License

By contributing, you agree that your contributions are licensed under the GNU General Public License version 3 only (GPL-3.0-only), the same as the rest of the project.
