#!/usr/bin/env perl
# tt++ static lint rules for tt-v3.  Driven by lint.sh -- see that file for usage.
#
# Reads a newline-separated file list on STDIN.  Environment:
#   ONLY           limit to one rule id (e.g. R002)
#   BASELINE       path to the baseline file ("" = no baseline handling)
#   BASELINE_MODE  compare | update | off
#
# Precedence when these disagree, per the maintainer's rule:
#   codebase convention  >  SKILL.md  >  this linter.
# So a rule here is only as good as the convention it was read off the tree.

use strict;
use warnings;

my $only          = $ENV{ONLY}          // "";
my $baseline_file = $ENV{BASELINE}      // "";
my $baseline_mode = $ENV{BASELINE_MODE} // "off";

my @files = grep { length } map { chomp; $_ } <STDIN>;

# ---------------------------------------------------------------------------
# Rule catalogue -- the single source of truth.  lint.sh --list prints this,
# and SKILL.md points at --list instead of keeping its own copy.
# ---------------------------------------------------------------------------
my @RULES = (
    [ "R001", "ERROR", "lowercase tt++ command in command position (#format -> #FORMAT)" ],
    [ "R002", "ERROR", "bare ';' mid-#NOP: the comment ends there, the rest of the line runs" ],
    [ "R003", "ERROR", "doubled & or \$ in a #SCRIPT/#SYSTEM body (2>&&1, \$\$?)" ],
    [ "R004", "ERROR", "unbalanced braces in file" ],
    [ "R005", "ERROR", "#CLASS ... READ / class_read {class} {file} points at a file that does not exist" ],
    [ "R006", "WARN",  "#RETURN {\$x} where x was filled by #SCRIPT (leaks the list form)" ],
    [ "R007", "WARN",  "#ACTION outside pkg/event_bus/ writes Char[State] directly" ],
    [ "R008", "WARN",  "EVENTS[...] should be Events[...] (tt++ vars are case sensitive)" ],
    [ "R009", "ERROR", "single '=' used as a comparison inside #IF/#ELSEIF/#WHILE" ],
    [ "R010", "WARN",  "#VAR/#UNVAR abbreviation -- the repo spells these #VARIABLE/#UNVARIABLE" ],
    [ "R011", "ERROR", "doubled backslash before a hex escape in #REPLACE (\\\\x7B matches nothing)" ],
    [ "R012", "ERROR", "#LOCAL named result -- #RETURN of a function called in the same alias overwrites it" ],
    [ "R013", "WARN",  "tasks/: bare callback / go -- a task walks through task_travel" ],
    [ "R014", "WARN",  "tasks/: runtime #DELAY / #TICKER outside #CLASS ... ASSIGN -- it outlives the task's teardown" ],
    [ "R015", "WARN",  "#DELAY body writes Task[STATE] (tests/ exempt) -- it can end whichever task is live when it fires" ],
    [ "R016", "WARN",  "Char[State] written outside #ACTION bodies (R007), pkg/event_bus/ and tests/" ],
    # R017 is reserved for task_ce (task 10-23-fh-resource-ownership E10).
    [ "R018", "ERROR", "a file that calls task_preempt / task_preempt_run reads Task[CONTEXT], a module context table <NAME>_CONTEXT, Callback[ or Travel[ (pkg/pkg_preempt.tin, pkg/pkg_task.tin, tests/ exempt)" ],
    [ "R019", "ERROR", "pkg/hooks/: a fan-out #EVENT {VARIABLE UPDATED Events[...] / Exception[...]} without its #NOP {hook-fanout <source> <value>} marker on the line above (e2e/tte hooks)" ],
    [ "R021", "ERROR", "#ECHO / #SHOW / #SHOWME outside pkg/pkg_print.tin and the event bus display layer pkg/event_bus/event_bus.tin (tests/, e2e/, .trellis/ exempt) -- log through Info / Warn / Error / Debug" ],
    [ "R022", "ERROR", "#SPLIT / #DRAW outside the display channel pkg/pkg_ui.tin and config.tin (tests/, e2e/, .trellis/ exempt); in pkg/pkg_ui.tin R021 allows only the row-addressed #ECHO {{text}{row}}" ],
    [ "R023", "ERROR", "raw #CLASS ... READ / KILL outside pkg/pkg_reload.tin (tests/, e2e/probe/, .trellis/ exempt; the engine bootstrap line #CLASS {reload} {READ} {./pkg/pkg_reload.tin} is allowed) -- load through class_read / class_kill so hot reload knows the class" ],
    [ "R024", "ERROR", "runtime #CLASS X ASSIGN / OPEN (inside an alias / function / action / event / ticker / delay body) into a class the hot reload KILLs -- target X_rt (class_kill X kills it too), task_gen, or a file-backed class this file #CLASS ... WRITEs (tests/, e2e/probe/, .trellis/, pkg/pkg_reload.tin exempt)" ],
    [ "R020", "ERROR", "Vitals written outside the ledger (#VARIABLE / #MATH / #LIST / #FORMAT / #CAT / #REPLACE / #UNVARIABLE; pkg/pkg_vitals_ledger.tin, pkg/event_bus/event_bus_vitals.tin, models/ and tests/ exempt) -- use vitals_spend / vitals_gain / vitals_set" ],
    [ "R025", "ERROR", "hot reload state vs constant: a variable path a definition body writes is state and needs a declaration on itself or an ancestor (state_init {path} {default} where it is set up, state_keep {path} for a runtime-only key under a load-time root, state_rebuilt {path} for one the replay rebuilds from code or files); a load-time constant must not sit under a state_init path (state_keep {X}: all of X is runtime state, load-time writes under it are initial values); no \$\$ in a state_init default -- index of the whole tree (tests/, e2e/, .trellis/, scripts/, runs/, profiles/, pkg/pkg_reload.tin exempt; *_rt ASSIGN blocks skipped); STATE_SCAN=1 prints the record" ],
);
my %SEV = map { $_->[0] => $_->[1] } @RULES;

if (($ENV{LIST_RULES} // "") eq "1") {
    printf("%s %-5s %s\n", @$_[0, 1, 2]) for @RULES;
    exit 0;
}

# Commands tt++ knows and this repo uses.  A lowercase spelling of one of these
# in command position is R001; anything not on the list is left alone so that
# user aliases (#gts) and session forms (#{gts}) are not false-flagged.
my @CMDS = qw(
  VARIABLE VAR LOCAL UNVARIABLE UNVAR MATH FORMAT REPLACE LIST CAT
  IF ELSE ELSEIF SWITCH CASE DEFAULT WHILE LOOP FOREACH PARSE BREAK CONTINUE
  FUNCTION RETURN ALIAS UNALIAS ACTION UNACTION EVENT UNEVENT TICKER UNTICKER
  DELAY UNDELAY CLASS SCRIPT SYSTEM LINE NOP ECHO SHOW SHOWME GAG UNGAG
  SUBSTITUTE UNSUBSTITUTE HIGHLIGHT BUFFER REGEXP GREP END SESSION READ WRITE KILL
);
# Map each lowercase spelling to the spelling this repo wants back.  #var and
# #unvar are abbreviations the codebase has all but abandoned (#VARIABLE 3601x
# vs #VAR 18x), so R001 steers straight to the long form.
my %CMD = map { lc($_) => $_ } @CMDS;
$CMD{var}        = "VARIABLE";
$CMD{unvar}      = "UNVARIABLE";
$CMD{unvariable} = "UNVARIABLE";

sub want { my $r = shift; return !$only || $only eq $r; }

my @findings;    # [ rule, sev, file, line, msg ]

sub report {
    my ($rule, $file, $line, $msg) = @_;
    return unless want($rule);
    push @findings, [ $rule, $SEV{$rule}, $file, $line, $msg ];
}

# ---------------------------------------------------------------------------
# Brace helpers
# ---------------------------------------------------------------------------

# Depth of unescaped braces in $s, starting from $d.
sub depth {
    my ($s, $d) = @_;
    for (my $i = 0; $i < length($s); $i++) {
        my $c = substr($s, $i, 1);
        if ($c eq "\\") { $i++; next }
        $d++ if $c eq "{";
        $d-- if $c eq "}";
    }
    return $d;
}

# Given a string and the index of its opening "{", return the index of the
# matching "}" , or -1 if the group does not close on this string.
sub match_brace {
    my ($s, $i) = @_;
    my $d = 0;
    for (my $j = $i; $j < length($s); $j++) {
        my $c = substr($s, $j, 1);
        if ($c eq "\\") { $j++; next }
        $d++ if $c eq "{";
        if ($c eq "}") { $d--; return $j if $d == 0 }
    }
    return -1;
}

# Split a line into (comment, code).  tt++ has no /* */ -- #NOP is the only
# comment form, and it is exactly as long as its single argument:
#   #NOP {braced text};  rest-is-code
#   #NOP unbraced text;  rest-is-code    <-- the R002 trap
# Returning the code tail is what lets R001 see a lowercase command hiding
# after a #NOP's terminating semicolon.
sub comment_split {
    my ($l) = @_;
    return ("", $l) unless $l =~ /^(\s*#NOP)(?![A-Za-z_])/;

    my $i = length($1);
    $i++ while $i < length($l) && substr($l, $i, 1) =~ /\s/;
    return ($l, "") if $i >= length($l);

    if (substr($l, $i, 1) eq "{") {
        my $end = match_brace($l, $i);
        return ($l, "") if $end < 0;    # block comment, continues on later lines
        return (substr($l, 0, $end + 1), substr($l, $end + 1));
    }

    my $d = 0;
    for (my $j = $i; $j < length($l); $j++) {
        my $c = substr($l, $j, 1);
        if ($c eq "\\") { $j++; next }
        $d++ if $c eq "{";
        $d-- if $c eq "}";
        if ($c eq ";" && $d <= 0) {
            return (substr($l, 0, $j + 1), substr($l, $j + 1));
        }
    }
    return ($l, "");
}

# The repository path a path-scoped rule (R013, R014, R016) judges.  A
# selftest fixture under selftest/<repo path> is judged as that repo path, so
# --selftest can show a tasks/ rule firing and a pkg/event_bus/ exemption
# holding.  Real files are judged by their own path (lint.sh passes them
# relative to the repository root).
sub scope_path {
    my ($f) = @_;
    $f =~ s{^\./}{};
    $f =~ s{^\.codex/skills/tintin-expert/selftest/}{};
    return $f;
}

# $code with every #NOP in command position (also mid-line, which
# comment_split leaves alone) blanked out, its argument included.  Blanked,
# not removed: offsets stay valid, and the argument's braces are balanced or
# run to the end of the line, so depth() over a prefix is unchanged where it
# matters.  Used by R013-R016.
sub blank_nops {
    my ($s) = @_;
    while ($s =~ /(?:^|[{;])\s*(#NOP)(?![A-Za-z_])/gi) {
        my $from = $-[1];
        my $i    = $+[1];
        $i++ while $i < length($s) && substr($s, $i, 1) =~ /\s/;
        my $end;
        if ($i < length($s) && substr($s, $i, 1) eq "{") {
            $end = match_brace($s, $i);
            $end = length($s) - 1 if $end < 0;
        } else {
            # Unbraced: up to the ';' or the '}' that closes the enclosing group.
            my $d = 0;
            for ($end = $i; $end < length($s); $end++) {
                my $c = substr($s, $end, 1);
                if ($c eq "\\") { $end++; next }
                $d++ if $c eq "{";
                if ($c eq "}") { last if $d == 0; $d-- }
                last if $c eq ";" && $d == 0;
            }
            $end--;
        }
        substr($s, $from, $end - $from + 1) = " " x ($end - $from + 1) if $end >= $from;
        pos($s) = $end + 1;
    }
    return $s;
}

# Index in $s (scanned from $from at depth $d) of the first '}' that brings
# the depth down to $floor, or -1 if the depth stays above it on this line.
sub close_at {
    my ($s, $from, $d, $floor) = @_;
    for (my $i = $from; $i < length($s); $i++) {
        my $c = substr($s, $i, 1);
        if ($c eq "\\") { $i++; next }
        $d++ if $c eq "{";
        if ($c eq "}") { $d--; return $i if $d <= $floor }
    }
    return -1;
}

# True when position $at of $s sits in a text argument of a command whose
# arguments are data, not commands (#VARIABLE {x} {go y}, Info {callback
# failed}).  One line only.  CE is not in the list: its queue runs each
# command through tt++, so CE {go x} still calls the go alias.
sub in_text_arg {
    my ($s, $at) = @_;
    my $pre = substr($s, 0, $at);
    return $pre =~ /(?:^|[{;])\s*(?:#(?:VARIABLE|VAR|LOCAL|FORMAT|SHOWME|ECHO|LIST)|Info|Warn|Error|Debug)\b(?:\s*(?:\{[^{}]*\}|[^\s{};]+))*\s*\{[^{}]*$/i;
}

# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------
for my $file (@files) {
    open(my $fh, "<", $file) or next;
    my @lines = <$fh>;
    close $fh;

    my $depth        = 0;
    my $in_event_bus = ($file =~ m{(?:^|/)pkg/event_bus/});
    my %script_vars;           # vars populated by #SCRIPT in this file
    my $action_depth  = -1;    # brace depth the current #ACTION body sits at
    my $script_depth  = -1;    # ... likewise for a #SCRIPT/#SYSTEM body
    my $nop_depth     = -1;    # ... likewise for a multi-line #NOP {...} block
    my $assign_depth  = -1;    # ... likewise for a multi-line #CLASS ... ASSIGN body
    my $delay_depth   = -1;    # ... likewise for a multi-line #DELAY body (R015)
    my $scope         = scope_path($file);
    my $in_tasks      = ($scope =~ m{^tasks/});
    my $in_tests      = ($scope =~ m{^tests/});
    my $scope_bus     = ($scope =~ m{^pkg/event_bus/});
    my $scope_hooks   = ($scope =~ m{^pkg/hooks/});
    # R018: a preempter (a file calling task_preempt / task_preempt_run) asks the framework, never another
    # module's private state.  Hits are collected per line and reported after the scan, once the call is seen.
    my $r018_exempt   = ($in_tests || $scope eq "pkg/pkg_preempt.tin" || $scope eq "pkg/pkg_task.tin");
    my $r020_exempt   = ($in_tests || $scope =~ m{^models/}
                         || $scope eq "pkg/pkg_vitals_ledger.tin" || $scope eq "pkg/event_bus/event_bus_vitals.tin");
    # R021: output goes through the print API (AGENTS.md hard constraints, task 11-11-send-log-hygiene).
    my $r021_exempt   = ($in_tests || $scope =~ m{^(?:e2e|\.trellis)/}
                         || $scope eq "pkg/pkg_print.tin" || $scope eq "pkg/event_bus/event_bus.tin");
    # R022 / R021 display channel (task 12-02-ui-hud-engine): status regions are reserved (#SPLIT) and drawn only in
    # pkg/pkg_ui.tin, with a row-addressed #ECHO {{text}{row}} (split_show: no trigger, no flush of a held tail).
    my $scope_ui      = ($scope eq "pkg/pkg_ui.tin");
    my $r022_exempt   = ($in_tests || $scope =~ m{^(?:e2e|\.trellis)/} || $scope_ui || $scope eq "config.tin");
    # R023 hot reload (task 12-10-hot-reload-engine): class_read / class_kill keep the registry the replay walks; a raw
    # READ is a class reload never re-reads, a raw KILL leaves a stale record. e2e/probe/ measures the raw primitives.
    my $r023_exempt   = ($in_tests || $scope =~ m{^(?:e2e/probe|\.trellis)/} || $scope eq "pkg/pkg_reload.tin");
    # R024 hot reload (task 12-10-hot-reload-runtime-classes): a node created at runtime belongs to the class open
    # then; the reload KILLs every registered code class but never its X_rt, so a pending delay, a registered handler
    # or a runtime variable lives in X_rt.  File-backed: a class this file also #CLASS ... WRITEs (written right
    # after the runtime write; a READ one is replayed from that file).  The shape, not a name list: lint.pl is public.
    my $r024_exempt   = $r023_exempt;
    my $def_depth     = -1;    # brace depth a multi-line definition command sits at (R024)
    my %r024_written;
    for my $wl (@lines) {
        while ($wl =~ /#CLASS\s+\{?([A-Za-z0-9_]+)\}?\s+\{?WRITE\b/gi) { $r024_written{$1} = 1 }
    }
    my $r018_calls    = 0;
    my @r018_hits;

    for my $n (0 .. $#lines) {
        my $ln = $n + 1;
        chomp(my $l = $lines[$n]);
        my $start_depth = $depth;

        # Inside a multi-line #NOP block nothing executes: only brace accounting
        # applies.  This is what stopped R001 firing on prose examples.
        my $in_nop_block = ($nop_depth >= 0);

        my ($comment, $code) = $in_nop_block ? ($l, "") : comment_split($l);

        # ---- R002 semicolon inside an unbraced #NOP ---------------------
        # Only the prose case is a bug.  A tail that starts with '#' is a real
        # command the author meant to run -- R001 below still vets its spelling.
        if (want("R002") && !$in_nop_block && $l =~ /^\s*#NOP\s+(?!\{)/) {
            my $tail = $code;
            $tail =~ s/^\s+|\s+$//g;
            if ($tail ne "" && $tail !~ /^#/) {
                report("R002", $file, $ln,
                       "#NOP ends at the first ';' -- '$tail' would run as a command");
            }
        }

        # ---- R001 lowercase command -------------------------------------
        # Command position only: start of line, or just after '{' or ';'.
        # Anywhere else a '#word' is payload text, not a command.
        if (want("R001") && length $code) {
            while ($code =~ /(?:^|[{;])\s*#([a-z][a-z_]*)\b/g) {
                my $c = $1;
                next unless exists $CMD{$c};
                report("R001", $file, $ln,
                       "lowercase command #$c -- write #$CMD{$c}");
            }
        }

        # ---- R010 #VAR / #UNVAR abbreviation ----------------------------
        if (want("R010") && length $code) {
            while ($code =~ /(?:^|[{;])\s*#(VAR|UNVAR)\b/g) {
                my $c = $1;
                report("R010", $file, $ln,
                       "#$c -- the repo spells this #$CMD{lc $c}");
            }
        }

        # ---- R011 doubled backslash before a hex escape in #REPLACE -----
        # tt++ reads ONE backslash here: {\x7B} matches '{' and {\\x7B}
        # matches nothing (measured 2026-10-05; it had silently disabled
        # SqlEscape's brace stripping).
        if (want("R011") && $code =~ /#REPLACE\b.*\\\\x[0-9A-Fa-f]{2}/) {
            report("R011", $file, $ln,
                   "doubled backslash before a hex escape in #REPLACE -- write \\x7B, \\\\x7B matches nothing");
        }

        # ---- R012 a local named result ---------------------------------
        # #RETURN stores into a variable named result, and that write lands in
        # a caller's #LOCAL result when the function is called directly in the
        # same alias body (measured 2026-10-05: an alias's #LOCAL result held the
        # called function's return value afterwards).
        if (want("R012") && $code =~ /#LOCAL\s+\{?result\}?(?:\s|;|$)/) {
            report("R012", $file, $ln,
                   "#LOCAL result -- a #RETURN in any \@function called here overwrites it, pick another name");
        }

        # ---- R003 over-escaped shell body -------------------------------
        # The body can span lines, so track it rather than testing one line.
        if ($code =~ /#(?:SCRIPT|SYSTEM)\b/) { $script_depth = $start_depth }
        if (want("R003") && $script_depth >= 0) {
            report("R003", $file, $ln,
                   "doubled & or \$ in a shell body -- tt++ passes these through verbatim, write 2>&1 / \$?")
                if $code =~ /2>&&1|\$\$\?|&&&/;
        }

        # ---- R006 #SCRIPT result returned as a list ---------------------
        if ($code =~ /#SCRIPT\s*\{?\s*([A-Za-z_][A-Za-z_0-9]*)/) { $script_vars{$1} = $ln }
        if (want("R006") && $code =~ /#RETURN\s*\{\s*\$([A-Za-z_][A-Za-z_0-9]*)\s*\}/) {
            my $v = $1;
            report("R006", $file, $ln,
                   "\$$v was filled by #SCRIPT at line $script_vars{$v}; return \$$v\[1] unless the caller wants every line")
                if exists $script_vars{$v};
        }

        # ---- R005 broken #CLASS READ ------------------------------------
        # #LINE QUIET marks a load the author expects to fail silently -- it is
        # how core.tin sources the gitignored config_local.tin.  Not a finding.
        # class_read {C} {F} (pkg/pkg_reload.tin) is the same load; its {optional} third
        # argument is the wrapper's #LINE QUIET.
        if (want("R005")
            && $code !~ /#LINE\s+\{?QUIET\}?/
            && $code !~ /\bclass_read\s+\{[^{}]+\}\s+\{[^{}]+\}\s+\{optional\}/
            && ($code =~ /#CLASS\s+\{?[^\s{}]+\}?\s+\{?(?:READ|read)\}?\s+\{([^{}]+)\}/
                || $code =~ /(?:^|[;{\s])class_read\s+\{[^\s{}]+\}\s+\{([^{}]+)\}/)) {
            my $p = $1;
            unless ($p =~ /[\$\@%]/) {
                $p =~ s{^\./}{};
                report("R005", $file, $ln, "#CLASS READ target not found: $p")
                    unless -f $p;
            }
        }

        # ---- R007 #ACTION mutating canonical state ----------------------
        if ($code =~ /#ACTION\b/) { $action_depth = $start_depth }
        if (want("R007") && $action_depth >= 0 && !$in_event_bus) {
            report("R007", $file, $ln,
                   "#ACTION writes Char[State] directly -- go through Events[...] then Hooks[...]")
                if $code =~ /#(?:VARIABLE|VAR|MATH|LIST)\s*\{?Char\[State\]/;
        }

        # Depth at the start of $code (a leading #NOP {...} comment is balanced).
        my $code_depth = depth(substr($l, 0, length($l) - length($code)), $start_depth);
        # R013-R016 read $cmd: $code with mid-line #NOP comments blanked out.
        my $cmd = blank_nops($code);

        # ---- R019 fan-out #EVENT without its hook-fanout marker ----------
        # The leaf block of a fan-out is generated from hook-leaf declarations (e2e/ttekit/hooks.py); the
        # marker on the line directly above the top-level #EVENT names its source.  Cross-file checks
        # (declarations, stale blocks) are the generator's: lint sees one file.
        if (want("R019") && $scope_hooks && $start_depth == 0
            && $code =~ /^\s*#EVENT\s*\{\s*VARIABLE UPDATED\s+((?:Events|Exception)\[[^{}]*\])\s*\}/) {
            my $src  = $1;
            my $prev = $n > 0 ? $lines[$n - 1] : "";
            if ($prev =~ /^\s*#NOP\s*\{\s*hook-fanout\s+(\S+)/) {
                report("R019", $file, $ln,
                       "fan-out #EVENT $src: the hook-fanout marker above names $1 -- name the #EVENT directly below it")
                    if $1 ne $src;
            } else {
                report("R019", $file, $ln,
                       "fan-out #EVENT $src without a hook-fanout marker above it -- add #NOP {hook-fanout $src <value>}, declare leaves with hook-leaf, run e2e/tte hooks");
            }
        }

        # ---- R018 a preempter reading private state (collected) ----------
        # Outside #NOP only ($cmd); the call in command position, so a name such as
        # task_preempt_release or text does not select the file.  A module's private
        # context table is any word-bounded upper-case <NAME>_CONTEXT.
        if (want("R018") && !$r018_exempt) {
            $r018_calls = 1 if $cmd =~ /(?:^|[{;])\s*task_preempt(?:_run)?(?![A-Za-z0-9_])/;
            push @r018_hits, [$ln, $1] if $cmd =~ /(Task\[CONTEXT\]|\b[A-Z][A-Z0-9_]*_CONTEXT\b|Callback\[|Travel\[)/;
        }

        # ---- R016 Char[State] written anywhere else ---------------------
        # Canonical state is written in hook handlers (pkg/event_bus/); R007
        # already reports #ACTION bodies, so this one skips them.  tests/
        # seed state on purpose.  Text (Info {#VARIABLE Char[State]...}) is
        # not a write.
        if (want("R016") && !$scope_bus && !$in_tests && $action_depth < 0) {
            while ($cmd =~ /#(?:VARIABLE|VAR|MATH|LIST)\s*\{?Char\[State\]/gi) {
                next if in_text_arg($cmd, $-[0]);
                report("R016", $file, $ln,
                       "Char[State] written outside the event bus -- publish Events[...] and let the hook handler write it");
                last;
            }
        }

        # ---- R021 #ECHO / #SHOW / #SHOWME outside the print API --------
        # Info / Warn / Error / Debug add the prefix, the level, the hold during a packet patch and the
        # session log; a raw #ECHO / #SHOW skips all of them.  Text (#NOP {#ECHO ...}) is not output.
        if (want("R021") && !$r021_exempt) {
            while ($cmd =~ /(?:^|[{;])\s*#(ECHO|SHOWME|SHOW)\b/gi) {
                next if in_text_arg($cmd, $-[1] - 1);
                next if $scope_ui && uc($1) eq "ECHO" && substr($cmd, $+[0]) =~ /^\s*\{\{/;
                report("R021", $file, $ln,
                       "#" . uc($1) . " -- log through Info / Warn / Error / Debug (pkg/pkg_print.tin)");
            }
        }

        # ---- R022 #SPLIT / #DRAW outside the display channel ------------
        if (want("R022") && !$r022_exempt) {
            while ($cmd =~ /(?:^|[{;])\s*#(SPLIT|DRAW)\b/gi) {
                next if in_text_arg($cmd, $-[1] - 1);
                report("R022", $file, $ln,
                       "#" . uc($1) . " -- screen regions belong to the display channel pkg/pkg_ui.tin");
            }
        }

        # ---- R023 raw #CLASS READ / KILL outside the reload engine -------
        if (want("R023") && !$r023_exempt) {
            while ($cmd =~ /(?:^|[{;\s])#CLASS\s+(\{[^{}]*\}|[^\s{};]+)\s+\{?(READ|KILL)\}?/gi) {
                my ($cls, $mode, $at, $end) = ($1, uc($2), $-[0], $+[0]);
                next if in_text_arg($cmd, $at);
                next if $cls =~ /^\{?reload\}?$/ && $mode eq "READ"
                        && substr($cmd, $end) =~ m{^\s*\{\./pkg/pkg_reload\.tin\}};
                report("R023", $file, $ln,
                       "raw #CLASS $mode -- use " . ($mode eq "READ" ? "class_read {C} {F}" : "class_kill {C}")
                       . " (pkg/pkg_reload.tin)");
            }
        }

        # ---- R020 Vitals written outside the ledger ---------------------
        # Vitals holds the last hp (pkg/event_bus/event_bus_vitals.tin); a module predicts a change
        # only through vitals_spend / vitals_gain / vitals_set (pkg/pkg_vitals_ledger.tin).  models/
        # declares the empty table, tests/ seed it.  A one-argument #VARIABLE {Vitals[x]} prints the
        # value (it is no write), and text (Info {#VARIABLE Vitals...}) is not a write either.
        if (want("R020") && !$r020_exempt) {
            while ($cmd =~ /(?:^|[{;])\s*#(VARIABLE|VAR|MATH|LIST|FORMAT|CAT|REPLACE|UNVARIABLE|UNVAR)\s*(\{?)\s*Vitals(?![A-Za-z0-9_])/gi) {
                my ($kw, $brace, $at, $end, $b2) = (uc $1, $2, $-[1] - 1, $+[0], $-[2]);
                next if in_text_arg($cmd, $at);
                my $resume = $end;
                # End of the first argument: its closing brace, or the end of the bare token.
                my $i;
                if ($brace eq "{") {
                    my $open = index($cmd, "{", $b2);
                    my $e = match_brace($cmd, $open);
                    $i = $e < 0 ? length($cmd) : $e + 1;
                } else {
                    $i = $end;
                    $i++ while $i < length($cmd) && substr($cmd, $i, 1) !~ /[\s;}]/;
                }
                pos($cmd) = $resume;
                my $j = $i;
                $j++ while $j < length($cmd) && substr($cmd, $j, 1) =~ /\s/;
                my $one_arg = ($j >= length($cmd) || substr($cmd, $j, 1) =~ /[;}]/);
                next if $one_arg && $kw !~ /^UNVAR/;
                report("R020", $file, $ln,
                       "#$kw writes Vitals outside the ledger -- use vitals_spend / vitals_gain / vitals_set (pkg/pkg_vitals_ledger.tin)");
            }
        }

        # ---- R013 bare callback / go in a task module -------------------
        # Command position only, not in a text argument; a task's walk goes
        # through task_travel so the framework can stop it with the task.
        # CE {go x} counts: the CE queue runs go as a tt++ command.
        if (want("R013") && $in_tasks) {
            while ($cmd =~ /(?:^|[{;])\s*(callback|go)\s+(?=[^\s;}])/g) {
                next if in_text_arg($cmd, $-[1]);
                report("R013", $file, $ln,
                       "bare $1 in a task module -- use task_travel {room} {on_arrive} [{on_fail}]");
            }
        }

        # ---- R014 runtime timer in a task module outside ASSIGN ---------
        # A #DELAY / #TICKER created at runtime (depth > 0: an alias, action
        # or event body) joins no class unless it sits in #CLASS ... ASSIGN,
        # so the teardown KILL of task_module misses it.  At depth 0 it runs
        # while the file is read and belongs to the class being read
        # (tests/class_ownership.test.tin case iii).
        # @owned: [from, to) ranges of this line inside an ASSIGN body.
        my @owned;
        if ($assign_depth >= 0 && $start_depth > $assign_depth) {
            my $cut = close_at($cmd, 0, $code_depth, $assign_depth);
            push @owned, [0, $cut < 0 ? length($cmd) : $cut];
            $assign_depth = -1 if $cut >= 0;
        }
        while ($cmd =~ /#CLASS\s+\{?[^\s{}]+\}?\s+\{?ASSIGN\b\}?\s*/gi) {
            my ($kw_at, $b) = ($-[0], $+[0]);
            next unless $b < length($cmd) && substr($cmd, $b, 1) eq "{";
            next if grep { $kw_at >= $_->[0] && $kw_at < $_->[1] } @owned;
            my $e = match_brace($cmd, $b);
            if ($e < 0) {
                push @owned, [$b, length($cmd)];
                $assign_depth = depth(substr($cmd, 0, $b), $code_depth) if $assign_depth < 0;
            } else {
                push @owned, [$b, $e];
            }
        }
        if (want("R014") && $in_tasks) {
            while ($cmd =~ /(?:^|[{;])\s*#(DELAY|TICKER)\b/gi) {
                my $kw = uc $1;
                my $at = $-[1] - 1;
                next if depth(substr($cmd, 0, $at), $code_depth) == 0;
                next if grep { $at >= $_->[0] && $at < $_->[1] } @owned;
                report("R014", $file, $ln,
                       "runtime #$kw outside #CLASS ... ASSIGN -- it outlives the task; wrap it in #CLASS {task_module_rt} {ASSIGN} {...}");
            }
        }

        # ---- R024 runtime #CLASS ASSIGN / OPEN into a reloaded class -----
        # @defs: [from, to) ranges of this line inside a definition command (its name and body; the name holds no
        # #CLASS).  A top-level #IF body is not one: it runs while the file is read (load time).
        my @defs;
        if ($def_depth >= 0 && $start_depth > $def_depth) {
            my $cut = close_at($cmd, 0, $code_depth, $def_depth);
            push @defs, [0, $cut < 0 ? length($cmd) : $cut];
            $def_depth = -1 if $cut >= 0;
        }
        while ($cmd =~ /(?:^|[{;])\s*#(?:ALIAS|FUNCTION|ACTION|EVENT|TICKER|DELAY|BUTTON|MACRO|TAB)\b/gi) {
            my $at = $+[0];
            next if grep { $at > $_->[0] && $at < $_->[1] } @defs;    # nested: covered
            my $d = depth(substr($cmd, 0, $at), $code_depth);
            # The command ends at a ';' at its own depth or the '}' of the enclosing group.
            my ($j, $dd) = ($at, $d);
            for (; $j < length($cmd); $j++) {
                my $c = substr($cmd, $j, 1);
                if ($c eq "\\") { $j++; next }
                $dd++ if $c eq "{";
                if ($c eq "}") { $dd--; last if $dd < $d }
                last if $c eq ";" && $dd == $d;
            }
            push @defs, [$at, $j];
            $def_depth = $d if $j >= length($cmd) && $dd > $d && $def_depth < 0;
        }
        if (want("R024") && !$r024_exempt) {
            while ($cmd =~ /(?:^|[{;\s])#CLASS\s+(\{[^{}]*\}|[^\s{};]+)\s+\{?(ASSIGN|OPEN)\b/gi) {
                my ($cls, $mode, $at) = ($1, uc($2), $-[0]);
                next unless grep { $at >= $_->[0] && $at < $_->[1] } @defs;
                next if in_text_arg($cmd, $at);
                $cls =~ s/^\{|\}$//g;
                next if $cls =~ /[\$\@%]/ || $cls =~ /_rt$/ || $cls eq "task_gen" || $r024_written{$cls};
                report("R024", $file, $ln,
                       "runtime #CLASS $cls $mode -- a reload KILLs $cls; use ${cls}_rt (class_kill $cls kills it too)");
            }
        }

        # ---- R015 #DELAY body writing Task[STATE] -----------------------
        # The delay fires later, possibly after the task that armed it ended:
        # its state write then completes or aborts the next task.  tests/
        # drive Task[STATE] from chained delays on purpose.  Only the body
        # (the command argument) counts, not a statement after the #DELAY.
        # @bodies: [from, to) ranges of this line inside a #DELAY body.
        my @bodies;
        if ($delay_depth >= 0 && $start_depth > $delay_depth) {
            my $cut = close_at($cmd, 0, $code_depth, $delay_depth);
            push @bodies, [0, $cut < 0 ? length($cmd) : $cut];
            $delay_depth = -1 if $cut >= 0;
        }
        while ($cmd =~ /(?:^|[{;])\s*#DELAY\b/gi) {
            my $i = $+[0];
            next if grep { $i > $_->[0] && $i < $_->[1] } @bodies;    # nested: covered
            # First argument: the name ({d} / d) or, for #DELAY {secs} {cmd}, the time.
            $i++ while $i < length($cmd) && substr($cmd, $i, 1) =~ /\s/;
            if ($i < length($cmd) && substr($cmd, $i, 1) eq "{") {
                my $e = match_brace($cmd, $i);
                next if $e < 0;
                $i = $e + 1;
            } else {
                $i++ while $i < length($cmd) && substr($cmd, $i, 1) !~ /[\s;{}]/;
            }
            $i++ while $i < length($cmd) && substr($cmd, $i, 1) =~ /\s/;
            next if $i >= length($cmd);
            if (substr($cmd, $i, 1) eq "{") {
                my $e = match_brace($cmd, $i);
                if ($e < 0) {
                    push @bodies, [$i, length($cmd)];
                    $delay_depth = depth(substr($cmd, 0, $i), $code_depth) if $delay_depth < 0;
                } else {
                    push @bodies, [$i, $e];
                }
            } else {
                my $e = $i;
                $e++ while $e < length($cmd) && substr($cmd, $e, 1) !~ /[;}]/;
                push @bodies, [$i, $e];
            }
        }
        if (want("R015") && !$in_tests) {
            report("R015", $file, $ln,
                   "#DELAY body writes Task[STATE] -- the task may have ended when it fires; guard it or let the framework own the timer")
                if grep { substr($cmd, $_->[0], $_->[1] - $_->[0]) =~ /#(?:VARIABLE|VAR|MATH)\s*\{?Task\[STATE/i } @bodies;
        }

        # ---- R008 EVENTS vs Events --------------------------------------
        report("R008", $file, $ln,
               "EVENTS[...] -- the repo namespace is Events[...] and tt++ vars are case sensitive")
            if want("R008") && $code =~ /\bEVENTS\[/;

        # ---- R009 assignment used as comparison -------------------------
        if (want("R009") && $code =~ /#(?:IF|ELSEIF|WHILE)\s*(\{)/) {
            my $open = $-[1];
            my $end  = match_brace($code, $open);
            my $cond = $end < 0 ? substr($code, $open + 1)
                                : substr($code, $open + 1, $end - $open - 1);
            my $probe = $cond;
            $probe =~ s/"[^"]*"//g;               # drop string literals
            $probe =~ s/\[=/[/g;                   # [=key] is strict lookup, not comparison
            $probe =~ s/[=!]==//g;                 # drop strict ===, !== (never regex)
            $probe =~ s/[=!<>~+\-*\/%|&^]=//g;    # drop ==, !=, >=, <=, +=, ...
            report("R009", $file, $ln,
                   "single '=' in a condition -- tt++ compares with ==")
                if $probe =~ /=/;
        }

        # ------------------------------------------------------------------
        # Brace accounting.  #END {\} is the repo idiom for "stop the script";
        # the escaped brace makes the line look unbalanced to a plain counter.
        # ------------------------------------------------------------------
        $depth = depth($l, $depth) unless $l =~ /^\s*#END\b/;

        # Open a #NOP block when its argument did not close on this line.
        if (!$in_nop_block && $comment ne "" && $code eq ""
            && $l =~ /^\s*#NOP\s*\{/ && $depth > $start_depth) {
            $nop_depth = $start_depth;
        }
        $nop_depth    = -1 if $nop_depth    >= 0 && $depth <= $nop_depth;
        $action_depth = -1 if $action_depth >= 0 && $depth <= $action_depth;
        $script_depth = -1 if $script_depth >= 0 && $depth <= $script_depth;
        $assign_depth = -1 if $assign_depth >= 0 && $depth <= $assign_depth;
        $delay_depth  = -1 if $delay_depth  >= 0 && $depth <= $delay_depth;
    }

    if ($r018_calls) {
        report("R018", $file, $_->[0],
               "a preempter reads $_->[1] -- private state of another module; ask \@TaskPreemptRefusal{} (the module declares \@TaskPreemptBlocker{})")
            for @r018_hits;
    }

    report("R004", $file, scalar(@lines),
           "unbalanced braces: file ends at depth $depth (expected 0)")
        if $depth != 0;
}

# ---------------------------------------------------------------------------
# R025 hot reload state vs constant (task 12-10-hot-reload-state-init).  The reload KILLs every code class and
# replays its files: a plain load-time #VARIABLE takes the file's value again (a constant), state_init keeps the live
# one.  A path a definition body writes is state.  A root created at load time belongs to the class being read, so a
# runtime key under it dies with the KILL unless a state_init on it or an ancestor records it for the snapshot.  The
# index spans the whole tree (a target run sees only its files); it is built from the statement structure, not a
# name list (lint.pl is public).
# ---------------------------------------------------------------------------
my %R025_DEF  = map { $_ => 1 } qw(ALIAS ALI FUNCTION FUNC ACTION ACT EVENT TICKER TICK DELAY BUTTON MACRO TAB
                                   SUBSTITUTE SUBS PROMPT);
my %R025_WR   = map { $_ => 1 } qw(VARIABLE VAR MATH FORMAT CAT REPLACE);
my %R025_LIST = map { $_ => 1 } qw(ADD CLEAR COLLAPSE CREATE DELETE EXPLODE FILTER INSERT REFINE REVERSE SET SHUFFLE
                                   SIMPLIFY SORT TOKENIZE ORDER);
my %R025_LOG  = map { $_ => 1 } qw(Info Warn Error Debug);

sub r025_exempt {
    my ($f) = @_;
    my $s = scope_path($f);
    return $s =~ m{^(?:tests|e2e|\.trellis|\.codex|\.claude|scripts|runs|profiles|logs?)/} || $s eq "pkg/pkg_reload.tin";
}

# Index just past the "}" matching the "{" at $i, bounded by $to.
sub r025_close {
    my ($t, $i, $to) = @_;
    my $d = 0;
    pos($$t) = $i;
    while ($$t =~ /\G[^\\{}]*([\\{}])/gc) {
        my $j = $-[1];
        return $to if $j >= $to;
        if ($1 eq "\\") { pos($$t) = $j + 2; next }
        if ($1 eq "{") { $d++; next }
        $d--;
        return $j if $d == 0;
    }
    return $to;
}

# Arguments of a statement: [text, from, braced].
sub r025_args {
    my ($t, $i, $to) = @_;
    my @a;
    while ($i < $to) {
        my $c = substr($$t, $i, 1);
        if ($c =~ /\s/) { $i++; next }
        if ($c eq "{") {
            my $e = r025_close($t, $i, $to);
            push @a, [ substr($$t, $i + 1, $e - $i - 1), $i + 1, 1 ];
            $i = $e + 1;
            next;
        }
        my $j = $i;
        while ($j < $to) {
            my $ch = substr($$t, $j, 1);
            if ($ch eq "\\") { $j += 2; next }
            last if $ch =~ /[\s{]/;
            $j++;
        }
        push @a, [ substr($$t, $i, $j - $i), $i, 0 ];
        $i = $j;
    }
    return @a;
}

# A variable path -> (root, [literal keys], dyn).  Keys stop at the first one holding $ @ % & * (dyn: the whole level).
sub r025_path {
    my ($p) = @_;
    $p =~ s/^\s+|\s+$//g;
    return () unless $p =~ /^([A-Za-z_][A-Za-z0-9_]*)/;
    my $root = $1;
    my $rest = substr($p, length($root));
    my @k;
    my $dyn = 0;
    while ($rest =~ /^\[/) {
        my ($d, $i) = (0, 0);
        for ($i = 0; $i < length($rest); $i++) {
            my $c = substr($rest, $i, 1);
            $d++ if $c eq "[";
            if ($c eq "]") { $d--; last if $d == 0 }
        }
        my $key = substr($rest, 1, $i - 1);
        $rest = $i + 1 <= length($rest) ? substr($rest, $i + 1) : "";
        if ($key eq "" || $key =~ /[\$\@%&*]/) { $dyn = 1; last }
        push @k, $key;
    }
    return () if $rest ne "" && !$dyn;
    return ($root, \@k, $dyn);
}

my (%r025_top, %r025_body, %r025_del, %r025_writer, @r025_calls, @r025_dd);
my %r025_lineof;

sub r025_line {
    my ($f, $pos) = @_;
    my $starts = $r025_lineof{$f};
    my ($lo, $hi) = (0, $#$starts);
    while ($lo < $hi) {
        my $mid = int(($lo + $hi + 1) / 2);
        if ($starts->[$mid] <= $pos) { $lo = $mid } else { $hi = $mid - 1 }
    }
    return $lo + 1;
}

# Record a write of $target (text) made at $pos under context $ctx.
sub r025_write {
    my ($f, $t, $pos, $target, $cmd, $ctx) = @_;
    return if $ctx->{rt};
    $target =~ s/^\s+|\s+$//g;
    if ($target =~ /^%(\d)$/) {
        $r025_writer{ $ctx->{def} } = $1 if $ctx->{body} && $ctx->{alias} && $ctx->{def} ne "";
        return;
    }
    my ($root, $k, $dyn) = r025_path($target);
    return unless defined $root;
    return if $ctx->{body} && $ctx->{locals}{$root};
    return if $root eq "info";
    my $rec = { root => $root, keys => $k, dyn => $dyn, file => $f, line => r025_line($f, $pos), cmd => $cmd };
    if ($cmd eq "UNVARIABLE") {
        push @{ $r025_del{$root} }, $rec if $ctx->{body};
        return;
    }
    if ($ctx->{body}) { push @{ $r025_body{$root} }, $rec } else { push @{ $r025_top{$root} }, $rec }
}

sub r025_seq {
    my ($f, $t, $i, $to, $ctx) = @_;
    while ($i < $to) {
        my $c = substr($$t, $i, 1);
        if ($c =~ /[\s;]/) { $i++; next }
        my ($j, $d) = ($to, 0);
        pos($$t) = $i;
        while ($$t =~ /\G[^\\{};\n]*([\\{};\n])/gc) {
            my $k = $-[1];
            last if $k >= $to;
            my $ch = $1;
            if    ($ch eq "\\") { pos($$t) = $k + 2 }
            elsif ($ch eq "{") { $d++ }
            elsif ($ch eq "}") { $d-- if $d > 0 }
            elsif ($d == 0) {
                # A newline followed by a line that opens with "{" continues the command (#ACTION {x} / {body}).
                if ($ch eq "\n" && substr($$t, $k + 1, $to - $k - 1) =~ /^[ \t\r\n]*\{/) { next }
                $j = $k;
                last;
            }
        }
        r025_stmt($f, $t, $i, $j, $ctx);
        $i = $j + 1;
    }
}

sub r025_sub {
    my ($f, $t, $a, $ctx) = @_;
    r025_seq($f, $t, $a->[1], $a->[1] + length($a->[0]), $ctx) if $a && $a->[2];
}

sub r025_stmt {
    my ($f, $t, $i, $to, $ctx) = @_;
    my $s = substr($$t, $i, $to - $i < 80 ? $to - $i : 80);
    if ($s =~ /^#([A-Za-z]+)/) {
        my $cmd = uc $1;
        my $word = $1;
        my @a = r025_args($t, $i + 1 + length($word), $to);
        return if $cmd eq "NOP";
        if ($R025_DEF{$cmd}) {
            my $name = @a ? $a[0][0] : "";
            $name =~ s/^\s+//;
            $name = (split /\s+/, $name)[0] // "";
            my $sub = { body => 1, def => $name, alias => ($cmd =~ /^ALI/ ? 1 : 0), locals => {}, rt => $ctx->{rt} };
            r025_sub($f, $t, $_, $sub) for @a[1 .. $#a];
            return;
        }
        # One argument: #VARIABLE x lists x, it writes nothing.
        if ($R025_WR{$cmd}) { r025_write($f, $t, $i, $a[0][0], "#$cmd", $ctx) if @a >= 2 || $cmd !~ /^VAR/; return }
        if ($cmd eq "UNVARIABLE" || $cmd eq "UNVAR") { r025_write($f, $t, $i, $a[0][0], "UNVARIABLE", $ctx) if @a; return }
        if ($cmd eq "SCRIPT") { r025_write($f, $t, $i, $a[0][0], "#SCRIPT", $ctx) if @a >= 2; return }
        if ($cmd eq "LOCAL" || $cmd eq "LOC") {
            if (@a && $a[0][0] =~ /^\s*([A-Za-z_][A-Za-z0-9_]*)/) { $ctx->{locals}{$1} = 1 }
            return;
        }
        if ($cmd eq "LIST") {
            return unless @a >= 2;
            my $sub = uc $a[1][0];
            if ($R025_LIST{$sub}) { r025_write($f, $t, $i, $a[0][0], "#LIST $sub", $ctx) }
            elsif ($sub =~ /^(?:SIZE|GET|FIND|INDEX)$/ && @a >= 3) { r025_write($f, $t, $i, $a[-1][0], "#LIST $sub", $ctx) }
            return;
        }
        if ($cmd eq "FOREACH") { r025_write($f, $t, $i, $a[1][0], "#FOREACH", $ctx) if @a >= 2; r025_sub($f, $t, $a[2], $ctx); return }
        if ($cmd eq "LOOP")    { r025_write($f, $t, $i, $a[2][0], "#LOOP", $ctx) if @a >= 3; r025_sub($f, $t, $a[3], $ctx); return }
        if ($cmd eq "PARSE")   { r025_write($f, $t, $i, $a[1][0], "#PARSE", $ctx) if @a >= 2; r025_sub($f, $t, $a[2], $ctx); return }
        if ($cmd =~ /^(?:IF|ELSEIF|WHILE|SWITCH|CASE)$/) { r025_sub($f, $t, $_, $ctx) for @a[1 .. $#a]; return }
        if ($cmd =~ /^(?:ELSE|DEFAULT)$/) { r025_sub($f, $t, $_, $ctx) for @a; return }
        if ($cmd eq "REGEXP") { r025_sub($f, $t, $_, $ctx) for @a[2 .. $#a]; return }
        if ($cmd eq "LINE")   { r025_sub($f, $t, $a[-1], $ctx) if @a; return }
        if ($cmd eq "CLASS") {
            return unless @a >= 2;
            my $cls  = $a[0][0];
            my $mode = uc $a[1][0];
            if ($mode eq "ASSIGN") {
                my %sub = %$ctx;
                $sub{rt} = 1 if $cls =~ /_rt$/;
                r025_sub($f, $t, $a[2], \%sub);
            } elsif ($mode eq "OPEN" && !$ctx->{body}) {
                $ctx->{rt} = ($cls =~ /_rt$/) ? 1 : 0;
            } elsif ($mode eq "CLOSE" && !$ctx->{body}) {
                $ctx->{rt} = 0;
            } elsif ($mode eq "SIZE" && @a >= 3) {
                r025_write($f, $t, $i, $a[2][0], "#CLASS SIZE", $ctx);
            }
            return;
        }
        # A session command (#gts {...}, lowercase #name) runs its argument there and then.
        if ($word =~ /^[a-z]/) { r025_sub($f, $t, $_, $ctx) for @a; return }
        return;
    }
    if ($s =~ /^#\{/ || $s =~ /^#\$/) {
        my @a = r025_args($t, $i + 1, $to);
        r025_sub($f, $t, $_, $ctx) for @a[1 .. $#a];
        return;
    }
    return unless $s =~ /^([A-Za-z_][A-Za-z0-9_]*)/;
    my $name = $1;
    return if $R025_LOG{$name};
    my @a = r025_args($t, $i + length($name), $to);
    if ($name eq "state_keep" || $name eq "state_rebuilt") {
        r025_write($f, $t, $i, $a[0][0], $name, $ctx) if @a && !$ctx->{body};
        return;
    }
    if ($name eq "state_init") {
        r025_write($f, $t, $i, $a[0][0], "state_init", $ctx) if @a;
        # Alias arguments are substituted once more than a #VARIABLE argument: $$x would become the value of x.
        push @r025_dd, [ $f, r025_line($f, $i) ] if @a >= 2 && $a[1][0] =~ /\$\$/;
        return;
    }
    push @r025_calls, [ $name, [ map { $_->[0] } @a ], $f, $i, { %$ctx } ] if @a;
    # An alias argument holding commands runs later (a callback, a delay body): runtime.
    my $sub = { body => 1, def => $ctx->{def} // "", alias => 0, locals => $ctx->{locals} // {}, rt => $ctx->{rt} };
    r025_sub($f, $t, $_, $sub) for @a;
}

sub r025_index_file {
    my ($f) = @_;
    open(my $fh, "<", $f) or return;
    local $/;
    my $t = <$fh>;
    close $fh;
    my @starts = (0);
    while ($t =~ /\n/g) { push @starts, pos($t) }
    $r025_lineof{$f} = \@starts;
    r025_seq($f, \$t, 0, length($t), { body => 0, def => "", alias => 0, locals => {}, rt => 0 });
}

# STATE_SCAN=1 prints the record (declarations and findings); STATE_SCAN=2 adds every load-time constant.
my $r025_scan = (($ENV{STATE_SCAN} // "") =~ /^[12]$/);
my $r025_all  = (($ENV{STATE_SCAN} // "") eq "2");
if (want("R025") || $r025_scan) {
    my @judge = grep { !r025_exempt($_) } @files;
    my @index;
    if (grep { m{^(?:\./)?\.codex/skills/tintin-expert/selftest/} } @files) {
        @index = @judge;
    } else {
        my %seen;
        my @tracked = grep { length } split /\0/, (`git ls-files -z -- '*.tin' 2>/dev/null` // "");
        @index = grep { !$seen{$_}++ && -r $_ && !m{^(?:\./)?\.codex/} && !r025_exempt($_) } (@tracked, @judge);
    }
    r025_index_file($_) for @index;
    # Writer aliases (#VARIABLE {%1} in an alias body): a call with a literal argument writes that path.
    for my $c (@r025_calls) {
        my ($name, $args, $f, $pos, $ctx) = @$c;
        my $n = $r025_writer{$name};
        next unless defined $n && defined $args->[ $n - 1 ];
        r025_write($f, undef, $pos, $args->[ $n - 1 ], "$name", $ctx);
    }
    my %judged = map { $_ => 1 } @judge;
    my $prefix = sub {    # keys $a a prefix of (or equal to) keys $b
        my ($ka, $kb) = @_;
        return 0 if @$ka > @$kb;
        for my $x (0 .. $#$ka) { return 0 if $ka->[$x] ne $kb->[$x] }
        return 1;
    };
    my $pstr = sub { my $r = shift; join("", $r->{root}, map { "[$_]" } @{ $r->{keys} }) . ($r->{dyn} ? "[*]" : "") };
    my @rec;    # [file, line, path, verdict, cmd]
    my $is_decl = sub { $_[0]{cmd} =~ /^state_(?:init|keep|rebuilt)$/ };
    my %done;
    for my $root (sort keys %r025_top) {
        my $bw    = $r025_body{$root} // [];
        my @decl  = grep { $is_decl->($_) } @{ $r025_top{$root} };
        my @plain = grep { !$is_decl->($_) } @{ $r025_top{$root} };
        my $covered = sub { my $k = shift; grep { $prefix->($_->{keys}, $k) } @decl };
        push @rec, [ $_->{file}, $_->{line}, $pstr->($_), "declared", $_->{cmd} ] for @decl;
        for my $tw (@plain) {
            my $state = grep { $prefix->($_->{keys}, $tw->{keys}) } @$bw;
            if ($state) {
                next if $covered->($tw->{keys});
                push @rec, [ $tw->{file}, $tw->{line}, $pstr->($tw), "needs-declaration", $tw->{cmd} ];
                $done{ $pstr->($tw) } = 1;
                report("R025", $tw->{file}, $tw->{line},
                       $pstr->($tw) . " is written in a definition body: a reload would reset it -- "
                       . ($tw->{cmd} =~ /^#(?:VARIABLE|VAR)$/ ? "state_init {path} {default}"
                                                             : "declare the list with state_init / state_keep"))
                    if $judged{ $tw->{file} };
            } elsif ($r025_all && !grep { @{ $_->{keys} } < @{ $tw->{keys} } && $prefix->($_->{keys}, $tw->{keys}) } @decl) {
                push @rec, [ $tw->{file}, $tw->{line}, $pstr->($tw), "constant", $tw->{cmd} ];
            } elsif (my ($d) = grep { $_->{cmd} eq "state_init" && @{ $_->{keys} } < @{ $tw->{keys} }
                                      && $prefix->($_->{keys}, $tw->{keys}) } @decl) {
                push @rec, [ $tw->{file}, $tw->{line}, $pstr->($tw), "constant-under-state", $tw->{cmd} ];
                report("R025", $tw->{file}, $tw->{line},
                       "constant " . $pstr->($tw) . " sits under declared state " . $pstr->($d) . " (" . $d->{file} . ":"
                       . $d->{line} . "): a reload puts the live value back over it -- declare the runtime keys, not the table")
                    if $judged{ $tw->{file} };
            }
        }
        # A runtime key under a root a reloaded class owns (it has a load-time write) dies with the KILL unless declared.
        next unless @plain || @decl > grep { $_->{cmd} ne "state_init" } @decl;
        for my $q (@$bw) {
            next if $covered->($q->{keys});
            my $p = $pstr->($q);
            next if $done{$p};
            next if $done{"$q->{file}\t$p"}++;
            push @rec, [ $q->{file}, $q->{line}, $p, "needs-key-declaration", $q->{cmd} ];
            report("R025", $q->{file}, $q->{line},
                   "runtime key $p under load-time root $root (" . $r025_top{$root}[0]{file}
                   . ") is lost on a reload -- state_keep {$p} (or state_init) where $root is set up")
                if $judged{ $q->{file} };
        }
    }
    for my $dd (@r025_dd) {
        report("R025", $dd->[0], $dd->[1],
               "\$\$ in a state_init default: alias arguments are substituted once more, so it becomes the value, not a literal \$ -- keep it a #VARIABLE or build the text at runtime")
            if $judged{ $dd->[0] };
    }
    if ($r025_scan) {
        print "# file\tline\tpath\tverdict\tcmd\n";
        printf("%s\t%d\t%s\t%s\t%s\n", @$_) for sort { $a->[0] cmp $b->[0] || $a->[1] <=> $b->[1] } @rec;
        exit 0;
    }
}

# ---------------------------------------------------------------------------
# Baseline
#
# The baseline records a COUNT per (rule, file), not per line.  Line numbers
# churn on every edit; counts do not.  A count going up -- or a (rule, file)
# pair appearing that was not there before -- is a new finding, even inside a
# file that was already dirty.  That is the case a bare total silently hides.
# ---------------------------------------------------------------------------
my %cur;
$cur{ $_->[0] . "\t" . $_->[2] }++ for @findings;

if ($baseline_mode eq "update") {
    open(my $out, ">", $baseline_file) or die "lint: cannot write $baseline_file: $!\n";
    print $out "# tt++ lint baseline for tt-v3 -- accepted pre-existing findings.\n";
    print $out "# Regenerate:  bash .codex/skills/tintin-expert/lint.sh --update-baseline\n";
    print $out "# Format: <rule>\\t<file>\\t<count>.  A count going up, or a new\n";
    print $out "# (rule, file) pair, is a NEW finding and fails the run.\n";
    print $out "$_\t$cur{$_}\n" for sort keys %cur;
    close $out;
    printf("lint: baseline written -- %d (rule, file) pairs, %d finding(s) across %d file(s)\n",
           scalar(keys %cur), scalar(@findings), scalar(@files));
    exit 0;
}

my %base;
my $have_baseline = 0;
if ($baseline_mode eq "compare" && -f $baseline_file) {
    open(my $in, "<", $baseline_file) or die "lint: cannot read $baseline_file: $!\n";
    while (<$in>) {
        next if /^\s*(#|$)/;
        chomp;
        my ($rule, $f, $c) = split /\t/;
        next unless defined $c;
        $base{"$rule\t$f"} = $c;
    }
    close $in;
    $have_baseline = 1;
}

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
my (@new, @baselined);
for my $f (@findings) {
    my $key = $f->[0] . "\t" . $f->[2];
    if ($have_baseline && ($base{$key} // 0) >= $cur{$key}) {
        push @baselined, $f;
    } else {
        push @new, $f;
    }
}

my @show = $have_baseline ? @new : @findings;
for my $f (sort { $a->[2] cmp $b->[2] || $a->[3] <=> $b->[3] } @show) {
    printf("%s:%s: [%s %s] %s\n", @$f[2, 3, 1, 0, 4]);
}

my $errors = grep { $_->[1] eq "ERROR" } @show;
my $warns  = grep { $_->[1] eq "WARN" }  @show;

print "\n";
if ($have_baseline) {
    # Pairs the baseline claims but the tree no longer has: fixed since the
    # baseline was cut.  Not a failure -- but the baseline is now overstated.
    #
    # Only pairs actually covered by THIS run can be judged.  A scoped run
    # (--only R002 tests/) does not visit the rest of the baseline, and
    # reporting those as "fixed" would invite an --update-baseline that
    # silently discards them.
    my %scanned = map { $_ => 1 } @files;
    my @fixed = grep {
        my ($rule, $f) = split /\t/;
        $scanned{$f} && want($rule) && ($cur{$_} // 0) < $base{$_}
    } sort keys %base;
    if (@fixed) {
        printf("fixed since baseline (%d pair(s)) -- refresh with --update-baseline:\n", scalar @fixed);
        for my $k (@fixed) {
            my ($rule, $f) = split /\t/, $k;
            printf("  %s %s  %d -> %d\n", $rule, $f, $base{$k}, $cur{$k} // 0);
        }
        print "\n";
    }
    printf("%d new error(s), %d new warning(s); %d baselined; %d file(s)\n",
           $errors, $warns, scalar(@baselined), scalar(@files));
} else {
    printf("%d error(s), %d warning(s) across %d file(s)\n",
           $errors, $warns, scalar(@files));
}

exit($errors > 0 ? 1 : 0);
