{ config, pkgs, lib, ... }:

let
  # Two llama-servers because one model cannot do both jobs. Editor completion
  # goes through llama-server's /infill, which needs the GGUF to declare
  # fim_pre / fim_suf / fim_mid token ids; Spark-X2.6-4B is a general chat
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
      "-hf" "bartowski/Spark-X2.6-4B-GGUF:Q4_K_M"

      # The name /v1/models reports, and so the one pi, shellm and llama.vim
      # send. Pinned because the default is the GGUF's own general.name, which
      # changes with the quant.
      "--alias" "spark-x2.6-4b"

      # The model goes to 1M. 9 of its 36 layers attend to all of it, so the
      # KV cache is about 2.3GiB here at f16 and half that at q8_0.
      "--ctx-size" "65536"
      "--cache-type-k" "q8_0"
      "--cache-type-v" "q8_0"

      # An explicit slot count turns the unified KV cache off, which splits
      # --ctx-size between the slots and leaves pi half its contextWindow.
      "--parallel" "2"
      "--kv-unified"

      # Saved prompts and checkpoints default to 8GiB and 32 a slot, and grew
      # the server to 7.5GB in a few hours. Not 0: a pi session that shellm or
      # llama.vim pushes out of its slot is restored from here.
      "--cache-ram" "1024"
      "--ctx-checkpoints" "4"

      # /health answers 200 while the model is unloaded, so llama-use does not
      # see the sleep; the next request loads it back.
      "--sleep-idle-seconds" "900"

      # Tool calling rides on the GGUF's chat template.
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
      # [PREFIX]/[SUFFIX]/[MIDDLE] answers 501 the same way Spark does.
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
