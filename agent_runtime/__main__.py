import argparse
from .demo import main

p=argparse.ArgumentParser(description='A1 offline walkthrough; refuses to overwrite an existing output directory')
p.add_argument('command',choices=['demo']);p.add_argument('--root',required=True)
a=p.parse_args();main(a.root)
