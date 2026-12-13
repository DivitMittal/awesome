{common-permissions, ...}: let
  checkout-cred = {
    name = "Checkout repo";
    uses = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"; # v7.0.1
    "with" = {
      fetch-depth = 1;
      persist-credentials = true;
    };
  };
  install-nix = {
    name = "Install Nix";
    uses = "nixbuild/nix-quick-install-action@e0ea8f6061c766e5c1d927cea8be769a1c5108a9"; # v36
  };
  magic-cache = {
    name = "Magic Nix Cache(Use GitHub Actions Cache)";
    uses = "DeterminateSystems/magic-nix-cache-action@84c0677f58dcedf3b91f8223ce36a9ea5b3c84b7"; # v15
  };
in {
  flake.actions-nix.workflows.".github/workflows/update-stars.yml" = {
    on = {
      workflow_dispatch = {};
      schedule = [
        {
          cron = "0 0 * * 0,3"; # Sun & Wed at 00:00 UTC
        }
      ];
    };
    jobs.refresh-stars = {
      environment.name = "awesome-list";
      permissions = common-permissions;
      steps = [
        checkout-cred
        install-nix
        magic-cache
        {
          name = "Generate stars.md";
          run = "nix run .#update-stars";
          env = {
            ## Token for the account that owns the stars. The default
            ## secrets.GITHUB_TOKEN authenticates as github-actions[bot] and
            ## cannot see personal star lists via viewer.*
            GITHUB_TOKEN = "\${{ secrets.AWESOME_GITHUB_TOKEN }}";
            ## Codeberg API token (any scope) — `/users/{u}/starred` requires auth.
            CODEBERG_TOKEN = "\${{ secrets.AWESOME_CODEBERG_TOKEN }}";
            ## Gitea API token (any scope). Defaults to gitea.com; override
            ## the instance via GITEA_URL if self-hosting.
            GITEA_TOKEN = "\${{ secrets.AWESOME_GITEA_TOKEN }}";
            ## GitLab personal access token (read_api scope).
            GITLAB_TOKEN = "\${{ secrets.AWESOME_GITLAB_TOKEN }}";
          };
        }
        {
          name = "Commit refreshed README.md";
          uses = "stefanzweifel/git-auto-commit-action@ba8f12b1ba51822476f48735ae8e6308bd9f8be6"; # v7.3.1
          "with" = {
            commit_message = "docs(stars): refresh GitHub, Codeberg, Gitea & GitLab stars in README";
            file_pattern = "README.md";
          };
        }
      ];
    };
  };
}
