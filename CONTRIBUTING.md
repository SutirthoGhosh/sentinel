# Contributing to Sentinel

Thank you for considering contributing to **Sentinel** – the local AI‑free motion surveillance app.

## How to get started

1. **Fork the repository** on GitHub and clone your fork:
   ```powershell
   git clone https://github.com/<your‑username>/sentinel.git
   cd sentinel
   ```
2. **Set up the development environment** (Windows 11 recommended):
   ```powershell
   # Ensure Python 3.10+ is on your PATH
   .\\.venv\\Scripts\\python.exe -m pip install --upgrade pip
   .\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
   .\\.venv\\Scripts\\python.exe -m pip install -r requirements-dev.txt
   ```
   The `setup.bat` script performs the same steps automatically.
3. **Run the application**:
   ```powershell
   start.bat
   ```
   The dashboard will open at `http://127.0.0.1:8000`.
4. **Run the test suite** to ensure everything works:
   ```powershell
   .\\.venv\\Scripts\\python.exe -m pytest -v
   ```
5. **Make your changes** – follow the existing code style (PEP 8, type hints, docstrings) and keep the public API stable.
6. **Submit a Pull Request** – push your branch to your fork and open a PR against the `main` branch. Include a clear description of what the change does and why it’s needed.

## Guidelines

- **Keep secrets out of the repo** – never commit `.env` or any token. The `.gitignore` already excludes these files.
- **Write tests** for new functionality. Place them under the `tests/` directory.
- **Update documentation** (`README.md`, inline comments) when you change behaviour.
- **Run the CI locally** (`pytest`) before pushing – the GitHub Actions workflow will run the same tests on Windows.
- **License** – all contributions are licensed under the MIT License.

## Code of Conduct

Please follow the [Contributor Covenant Code of Conduct](https://www.contributor-covenant.org/version/2/1/code_of_conduct/).
