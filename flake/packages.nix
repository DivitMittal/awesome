{...}: {
  perSystem = {pkgs, ...}: let
    flakeIgnore = [
      "E501" # line too long
      "W503" # line break before binary operator
      "W504" # line break after binary operator
      "W292" # no newline at end of file (intentional, per .editorconfig)
      "E203" # whitespace before ':'
      "E731" # lambda assignment
      "E741" # ambiguous variable name
    ];
  in {
    packages = {
      update-stars = pkgs.writers.writePython3Bin "update-stars" {inherit flakeIgnore;} (builtins.readFile ../scripts/update_stars.py);
      reconcile-lists = pkgs.writers.writePython3Bin "reconcile-lists" {inherit flakeIgnore;} (builtins.readFile ../scripts/reconcile_lists.py);
    };
  };
}