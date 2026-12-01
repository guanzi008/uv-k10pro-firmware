"""用前后两版 ARM 算术入口的确切位型作对照，包括下溢边界和 NaN 负载。"""
import argparse, json, random
from pathlib import Path
from unicorn.arm_const import UC_ARM_REG_R1
from replay_arm import Lab

def compare(old, new):
    labs = Lab(old),Lab(new)
    rng = random.Random(80149)
    checks = {}
    for p,max_exp,tag in ((23,255,'f'),(52,2047,'d')):
        one = 1 << p
        sign = (max_exp+1)*one
        inf = max_exp*one
        edge = (0,1,2,3,one//2,one-1,one,one+1,inf-1,inf,inf+1,inf+one//2,inf+one-1)
        samples = [x | s for x in edge for s in (0,sign)]
        pairs = [(a,b) for a in samples for b in samples]
        # 有意产生靠近最小次正规、最小正规、最大正规数的商，叠加半 ulp 及相邻输入。
        for exp in (1,2,3,10,max_exp//2-1,max_exp//2,max_exp-2):
            for output in (-p-2,-p-1,-p,0,1,2,max_exp-1,max_exp,max_exp+1):
                other = exp-output+max_exp//2
                if 1 <= other < max_exp:
                    for mant in (0,1,2,one//2,one-2,one-1):
                        pairs.extend(((exp*one+mant,other*one+f) for f in (0,1,one-1)))
        pairs.extend((rng.randrange(2*sign),rng.randrange(2*sign)) for _ in range(2500))
        for operation in ('add','sub','mul','div'):
            name = '__aeabi_'+tag+operation
            for a,b in pairs:
                args = [a,b] if p == 23 else [a & 0xffffffff,a >> 32,b & 0xffffffff,b >> 32]
                def run(lab):
                    value = lab.call(name,*args)
                    return value if p == 23 else value | lab.uc.reg_read(UC_ARM_REG_R1) << 32
                prev,cur=map(run,labs)
                assert prev == cur, (name,hex(a),hex(b),hex(prev),hex(cur))
            checks[name] = len(pairs)
    return checks
if __name__ == '__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('old',type=Path)
    p.add_argument('new',type=Path)
    args=p.parse_args()
    print(json.dumps(compare(args.old,args.new),indent=2))
