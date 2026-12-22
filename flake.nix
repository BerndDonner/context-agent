{
  description = "ConTeXt Agent - development shell";

  inputs = {
    nixos-config.url = "github:BerndDonner/NixOS-Config";
    nixpkgs.follows = "nixos-config/nixpkgs";
  };

  outputs = { self, nixpkgs, nixos-config, ... }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs {
        inherit system;
        config.allowUnfree = true;
        overlays = [
          nixos-config.overlays.unstable
          nixos-config.overlays.pygame-avx2
        ];
      };

      # This project pins the SDK major/minor in pyproject.toml.
      # Do not inherit the build hooks or dependencies of nixpkgs' newer SDK.
      openaiPinned = pkgs.python3Packages.buildPythonPackage (finalAttrs: {
        pname = "openai";
        version = "2.47.0";
        pyproject = true;

        src = pkgs.fetchPypi {
          inherit (finalAttrs) pname version;
          hash = "sha256-TiBVSKzUME8jW4YgImmRLlW8iCcLFdKgUforU7kDQ6Y=";
        };

        postPatch = ''
          substituteInPlace pyproject.toml --replace-fail "hatchling==1.26.3" "hatchling"
        '';

        build-system = with pkgs.python3Packages; [
          hatchling
          hatch-fancy-pypi-readme
        ];

        dependencies = with pkgs.python3Packages; [
          httpx
          pydantic
          typing-extensions
          anyio
          distro
          sniffio
          tqdm
          jiter
        ];

        # Keep the existing SDK import check; the project's own offline
        # integration tests run through its smoke-test app.
        doCheck = false;
        pythonImportsCheck = [ "openai" ];
      });

      pythonDev = nixos-config.lib.mkPythonDevShell;
    in
    {
      apps.${system}.smoke-test = nixos-config.lib.mkSmokeTest {
        inherit pkgs;
        command = [ "bash" "-ec" ''
          : "''${OPENAI_API_KEY:?OpenAI secret was not loaded}"
          python -m context_agent --help
          env -u OPENAI_API_KEY python -m pytest -q
        '' ];
      };

      devShells.${system}.default = pythonDev {
        inherit pkgs;
        inputs = { inherit nixos-config nixpkgs; };
        checkInputs = [ "nixos-config" ];
        secretSets = [ "openai" ];
        flakeLockPath = ./flake.lock;
        symbol = "🐍";
        pythonVersion = pkgs.python3;

        pythonPackages = ps: [
          # Laufzeitabhängigkeiten von context-agent
          ps.pyyaml
          ps.pydantic
          openaiPinned
          ps.pymupdf

          # Python-Entwicklungswerkzeuge
          ps.pytest
          ps.mypy
        ];

        extraPackages = with pkgs; [
          # Zusätzliche Kommandozeilenwerkzeuge
          unstable.python3Packages.ruff
          vscode-fhs
        ];

        extraShellHook = ''
          export PYTHONPATH="$PWD/src''${PYTHONPATH:+:$PYTHONPATH}"
          ln -sfn "$(command -v python)" .nix-python

          # CLI ohne Installation in das unveraenderliche Nix-Python.
          context-agent() {
            python -m context_agent "$@"
          }
        '';

        message = "🐍 ConTeXt Agent - development shell ready";
      };
    };
}
