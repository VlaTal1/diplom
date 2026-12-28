#!/usr/bin/env bash
# Прослуховування фрагментів по черзі через pw-play (PipeWire).
# Використання:  ./слухати.sh stress [номер]   або   ./слухати.sh asr [номер]
# Клавіші (без Enter, будь-яка розкладка):
#   пробіл / Enter – ще раз     →  або n / т – далі     ←  або p / з – назад
#   g / п – перейти до номера   q / й – вихід
cd "$(dirname "$0")"
set_name="${1:-stress}"
n="${2:-1}"
if [ "$set_name" = "stress" ]; then prefix="s"; form="наголос_бланк.csv"; else prefix="a"; form="asr_бланк.csv"; fi
total=$(ls "$set_name" | wc -l)
player="pw-play"; command -v pw-play >/dev/null || player="aplay -q"

show() {
  python3 -c "
import csv,sys
for r in list(csv.reader(open(sys.argv[1],encoding='utf-8-sig'),delimiter=';'))[1:]:
    if r[0]==sys.argv[2]:
        print(r[2] + ('   голосні: ' + r[4] if sys.argv[3]=='stress' else ''))
" "$form" "$n" "$set_name"
}

while true; do
  f=$(printf "%s/%s%03d.wav" "$set_name" "$prefix" "$n")
  printf "\n%d / %d   %s\n" "$n" "$total" "$(show)"
  $player "$f"
  printf "[пробіл – ще раз, → / n – далі, ← / p – назад, g – номер, q – вихід] "
  IFS= read -rsn1 k
  if [ "$k" = $'\e' ]; then
    IFS= read -rsn2 -t 0.1 rest
    case "$rest" in
      "[C") k="n" ;;
      "[D") k="p" ;;
    esac
  fi
  case "$k" in
    n|N|т|Т) [ "$n" -lt "$total" ] && n=$((n+1)) ;;
    p|P|з|З) [ "$n" -gt 1 ] && n=$((n-1)) ;;
    q|Q|й|Й) echo; break ;;
    g|G|п|П)
      echo; read -r -p "Номер фрагмента: " num
      if [[ "$num" =~ ^[0-9]+$ ]] && [ "$num" -ge 1 ] && [ "$num" -le "$total" ]; then n=$num; fi ;;
    *) ;;  # пробіл, Enter або будь-що інше – повторити
  esac
done
