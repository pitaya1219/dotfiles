{ config, pkgs, lib, ... }:

let
  # Two llama-servers because one model cannot do both jobs. Editor completion
  # goes through llama-server's /infill, which needs the GGUF to declare
  # fim_pre / fim_suf / fim_mid token ids; gemma-4-E4B-it is a general chat
  # model and carries none, so /infill answers 501 "Infill is not supported by
  # this model". Nor can this 16GB machine hold both at once, so llama-use
  # below unloads one agent before loading the other, and only the chat one
  # comes up at login -- it is what pi, shellm and llama.vim's instruction
  # feature talk to.
  chat = {
    label = "cpp.llama.server";
    logName = "llama-server";

    # Ollama's port. Nothing here speaks the Ollama protocol, but koi already
    # serves its llama-server on 11434 (homelab's llama_model_server_port), so
    # keeping it means the two endpoints differ only by host. shared/programs/
    # bare.nix does put ollama on this profile, so `ollama serve` would collide
    # — whichever binds first wins and the other exits.
    port = 11434;

    readyPath = "/health";

    args = [
      # 3.22GB. -hf also finds the repo-root mtp-gemma-4-E4B-it.gguf, the QAT
      # drafter at Q4_0 (60MB), which --spec-type below needs; a quant whose
      # repo has no root mtp- file needs --model-draft instead.
      "-hf" "unsloth/gemma-4-E4B-it-qat-GGUF:UD-Q2_K_XL"

      # Measured with this file at 131072 ctx: code went from 26 tok/s to 39-42
      # (36% of drafts accepted), Japanese prose dropped from 25 to 14-15
      # (about 20%). A draft length of 2 was no better on either.
      "--spec-type" "draft-mtp"
      "--spec-draft-n-max" "4"

      # -hf otherwise pulls mmproj-BF16 too, about 1GB resident for image
      # input that nothing on this profile sends.
      "--no-mmproj"

      # The name /v1/models reports, and so the one pi, shellm and llama.vim
      # send. Pinned because the default is the GGUF's own general.name, which
      # changes with the quant.
      "--alias" "gemma-4-e4b"

      # Half of Gemma 4 E4B's 131072. The server sits at about 1.4GB idle and
      # 1.7GB with 60k tokens in context; the full window costs another 1GB
      # up front, and prefill at 135-270 tok/s makes a cold 60k prompt take
      # about five minutes already.
      "--ctx-size" "65536"

      # unsloth ships chat-template fixes inside the GGUF, and their README is
      # explicit that llama.cpp only picks them up under --jinja. Tool calling
      # rides on the same template, which an agent needs.
      "--jinja"
    ];
  };

  fim = {
    label = "cpp.llama.server.fim";
    logName = "llama-fim-server";

    # llama.vim's own default endpoint, and what the preset below picks.
    port = 8012;

    readyPath = "/health";

    args = [
      # llama.cpp's preset for editor completion. It pulls
      # ggml-org/Qwen2.5-Coder-3B-Q8_0-GGUF (3.29GB, base rather than instruct
      # — the FIM tokens are what matter, not chat ability) and sets
      # --batch-size and --ubatch-size 1024, --ctx-size 0 (the model's own 32k)
      # and --cache-reuse 256, so an unchanged prefix is not reprocessed on
      # every keystroke.
      #
      # A replacement has to be a model llama.cpp can recognise FIM tokens in:
      # src/llama-vocab.cpp matches the Qwen, Granite, DeepSeek, CodeLlama,
      # GLM-4.5 and Falcon spellings and nothing else, so one using Mistral's
      # [PREFIX]/[SUFFIX]/[MIDDLE] answers 501 the same way gemma does.
      "--fim-qwen-3b-default"
    ];
  };

  logDir = "${config.home.homeDirectory}/.local/share";

  readyUrl = server: "http://127.0.0.1:${toString server.port}${server.readyPath}";

  # `-hf` pulls weights into LLAMA_CACHE on first start, so nothing here copies
  # multi-GB files through the Nix store or an activation script. A first run
  # therefore serves nothing until the download finishes; `tail -f` the log.
  mkAgent = { label, logName, port, args, runAtLoad, keepAlive, ... }: {
    enable = true;
    config = {
      Label = label;
      ProgramArguments = [
        "${pkgs.llama-cpp}/bin/llama-server"
        "--host" "127.0.0.1"
        "--port" (toString port)
        "--n-gpu-layers" "999"
      ] ++ args;
      EnvironmentVariables = {
        HOME = config.home.homeDirectory;
        LLAMA_CACHE = "${config.home.homeDirectory}/.cache/llama.cpp";
      };
      RunAtLoad = runAtLoad;
      KeepAlive = keepAlive;
      StandardOutPath = "${logDir}/${logName}.log";
      StandardErrorPath = "${logDir}/${logName}-error.log";
    };
  };

  llama-use = pkgs.writeShellApplication {
    name = "llama-use";
    runtimeInputs = with pkgs; [ curl gnugrep coreutils ];
    # launchctl comes from the macOS system path, which runtimeInputs prepends
    # to rather than replaces.
    text = ''
      CHAT_LABEL="${chat.label}"
      CHAT_READY_URL="${readyUrl chat}"
      FIM_LABEL="${fim.label}"
      FIM_READY_URL="${readyUrl fim}"
      export CHAT_LABEL CHAT_READY_URL FIM_LABEL FIM_READY_URL
    '' + builtins.readFile ../../tools/llama-use/llama-use.sh;
    meta = {
      description = "Load exactly one of the local llama-servers and wait for it to answer";
      mainProgram = "llama-use";
    };
  };
in
{
  home.packages = [ pkgs.llama-cpp llama-use ];

  launchd.agents.llama-server = mkAgent (chat // {
    runAtLoad = true;
    keepAlive = true;
  });

  # Neither flag is set, so this one comes up only when llama-use asks for it.
  # KeepAlive would defeat that by starting it at login alongside the other.
  launchd.agents.llama-fim-server = mkAgent (fim // {
    runAtLoad = false;
    keepAlive = false;
  });
}
