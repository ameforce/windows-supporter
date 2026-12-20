"""Keep comtypes.gen writable inside each extracted PyInstaller bundle.

The package in the Python archive alone has no directory on disk. Shipping
this file as data lets comtypes generate wrappers here instead of using TEMP.
"""
