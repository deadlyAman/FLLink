
import sys
sys.argv = [sys.argv[0]] + sys.argv[1:]
exec(open(sys.argv[3], encoding="utf-8").read().split("here = os.path")[0])
inject(int(sys.argv[1]), sys.argv[2])
print("injected")
