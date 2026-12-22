#!/usr/bin/env python3
"""TikTok chunk plan: live invalid_params fix 2026-12-22."""
import sys, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT))
MB=1024*1024
class ChunkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m; cls.app=m
    def plan(self,size): return self.app._tiktok_chunk_plan(size)
    def ranges(self,size):
        c,n=self.plan(size); return list(self.app._tiktok_chunk_ranges(size,c,n))
    def test_sizes(self):
        self.assertEqual(self.plan(1*MB),(1*MB,1))
        self.assertEqual(self.plan(int(6.7*MB)),(int(6.7*MB),1))  # live failing size class
        self.assertEqual(self.plan(64*MB),(64*MB,1))
        self.assertEqual(self.plan(100*MB),(10*MB,10))
        self.assertEqual(self.plan(200*MB),(10*MB,20))
        self.assertEqual(self.plan(105*MB),(10*MB,10))  # floor, last absorbs 5MB
    def test_ranges_cover_exactly(self):
        for size in (1*MB,int(6.7*MB),64*MB,100*MB,105*MB,200*MB,65*MB):
            rs=self.ranges(size)
            self.assertEqual(rs[0][0],0); self.assertEqual(rs[-1][1],size)
            self.assertEqual(sum(e-s for s,e in rs),size)
            for (s,e),(s2,e2) in zip(rs,rs[1:]): self.assertEqual(e,s2)
    def test_floor_rule(self):
        for size in (65*MB,100*MB,105*MB,200*MB):
            c,n=self.plan(size); self.assertEqual(n,size//c)
if __name__=="__main__": unittest.main()
