REM Test script that fails - exits 3
echo "fail script stdout"
echo "fail script stderr" 1>&2
exit 3
