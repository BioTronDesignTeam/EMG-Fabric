import numpy as np # NumPy is used for arrays, CSV files, mathetmatical operations, etc
import matplotlib.pyplot as plt # Used for plotting graphs
from analog import AnalogFrontEnd # Imports class from analog.py

# 1. Load the 2-column (time, voltage) PWL CSV files 
# - Can add different datasets to test if needed

# delimiter is how NumPy tells how values in file are separated
data_v1 = np.loadtxt("synthetic_emg_v1_pwl.csv", delimiter=",") 
data_v2 = np.loadtxt("synthetic_emg_v2_pwl.csv", delimiter=",")

# t is the time, v1/v2 is the voltage
t = data_v1[:, 0] # "Take every row and column 0"
v1 = data_v1[:, 1]
v2 = data_v2[:, 1]

# 2. Run both CSV arrays through your Python AnalogFrontEnd
afe = AnalogFrontEnd(fs=2000.0) # fs is the sampling rate (ie. 2000 samples/second)
                                # many filters like high-pass need to know how fast 
                                # the data was sampled
v_out = afe.process_chunk(v1, v2) # process_chunk is a function defined in AnalogFrontEnd
                                # Output is v_out which should match V(vout) from LTspice

# 3. Print numerical checks to compare against LTspice V(vout) plot
print(f"DC Mean (target ~1.65V): {np.mean(v_out):.3f} V") # Sum of all Samples / # of samples
print(f"Min / Max Voltage (target 0.0 - 3.3 V): {np.min(v_out):.3f} V / {np.max(v_out):.3f} V")

# Check peak-to-peak swing during rest vs. the two contraction bursts
# Boolean Values (True or False if time falls within selected range)
rest_mask = (t >= 1.25) & (t <= 1.65) 
burst1_mask = (t >= 0.40) & (t <= 1.20)
burst2_mask = (t >= 1.70) & (t <= 2.65)

# Vpp, ptp means peak-to-peak
# Small EMG Activity = small Vpp, Large EMG Activity = large Vpp
# Burst Vpp should > Rest Vpp
print(f"Rest Vpp (1.25-1.65 s):    {np.ptp(v_out[rest_mask]): .3f} V") 
print(f"Burst 1 Vpp (0.40-1.20 s): {np.ptp(v_out[burst1_mask]): .3f} V")
print(f"Burst 2 Vpp (1.70-2.65 s): {np.ptp(v_out[burst2_mask]): .3f} V")

# 4. Plot the output waveform to visually match LTspice
plt.figure(figsize=(10,4)) #10 inches wide, 4 inches high
plt.plot(t, v_out, color="limegreen", linewidth=0.7, label="Python V(vout)")
# Midscale reference line for sine wave
plt.axhline(1.65, color="gray", linestyle="--", linewidth=0.8, label="1.65 V ADC Midscale")
plt.ylim(0.0, 3.3)
plt.xlim(0.0, 3.0)
plt.xlabel("Time (s)")
plt.ylabel("Voltage (V)")
plt.title("Python Analog Front-End Output (Compare with LTspice V(vout))")
plt.grid(True, alpha=0.3) # turns on gridlines, alpha sets line density
plt.legend(loc="upper right") # labels are in top right
plt.tight_layout() # automatically adjusts spacing so labels aren't cut off
plt.show()