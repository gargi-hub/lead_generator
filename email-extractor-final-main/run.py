import sys
import os
from engine.pipeline import Pipeline
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
if __name__ == "__main__":

    pipeline = Pipeline()

    pipeline.run()