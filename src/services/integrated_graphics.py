"""The graphics built into each laptop CPU: one table, no guessing by name.

A CPU's built-in graphics are fixed by its model: every "Core Ultra 5 225H" has
an Arc 130T, whatever its ad calls it. Names do not tell which: the i7-5500U
has HD 5500 and the i7-5650U the faster HD 6000. So each CPU is listed.

Sources (December 2026): Wikipedia's lists of Intel Core mobile, Celeron and
Pentium processors and of AMD processors with 3D graphics. For the CPUs these
leave out or disagree on:

  * Ryzen 5 125 and 7533HS, Ryzen 7 155, Ryzen AI 7 345 and Ryzen 9 9955HX:
    AMD's product pages; the other Ryzen 7000HX to 9000HX: Notebookcheck.
  * The Ryzen 100 and 200 chips added in July 2026 (155, 225 and others):
    Wccftech's table.
  * Snapdragon X and X2: Qualcomm's product pages.
  * Core Ultra HX: Intel's product pages ("Intel Graphics", not Arc).
  * Core 5 205H and Core 7 230H, sold with their graphics disabled:
    Notebookcheck.
  * Embedded ("E"), Xeon and Ryzen PRO chips: the ordinary chip each is built as.

Some names differ from the maker's, to tell apart graphics that perform apart.
Intel sells parts of 16 to 64 execution units as "UHD Graphics", and of one to
four Xe cores as "Intel Graphics": here their size follows the name ("UHD
Graphics 48EU", "Graphics 4Xe", or "2Xe3" for the third generation of cores).
AMD calls the graphics of the Ryzen 4000, 5000 and 7030 series "Radeon
Graphics"; here they are "Vega" with their number of compute units. Intel calls
those of the Core 5 120U and its like "Intel Graphics", but they are the Iris
Xe of the i5-1335U; and those of the Core 5 210H, but they are a small UHD. The
Snapdragon X1-26-101 has an Adreno X1-85 at half its clock: an X1-45 in effect.
"""

from __future__ import annotations

import re

from src.services.hardware_benchmarks import benchmark_key, lookup_keys, misnamed_keys

__all__ = ["GRAPHICS_OF", "NO_GRAPHICS", "built_in_graphics"]

#: What the table holds for a CPU sold without built-in graphics.
NO_GRAPHICS = ""

#: {graphics: {start of the CPU's name: the models that have them}}
_TABLE = {
    "AMD Radeon 610M": {
        "AMD Athlon Gold ": "7220E 7220U",
        "AMD Athlon Silver ": "7120E 7120U",
        "AMD Ryzen 3 ": "30 7020U 7320C 7320U",
        "AMD Ryzen 5 ": "40 7520C 7520U 7645HX",
        "AMD Ryzen 7 ": "7745HX 7840HX 8745HX 8840HX",
        "AMD Ryzen 9 ": "7845HX 7940HX 7945HX 8940HX 8945HX 9850HX 9955HX",
    },
    "AMD Radeon 660M": {
        "AMD Ryzen 3 ": "110 7335U",
        "AMD Ryzen 5 ": "130 150 6600H 6600HS 6600U 6650H 6650HS 6650U 7533HS 7535H 7535HS 7535U",
    },
    "AMD Radeon 680M": {
        "AMD Ryzen 7 ": "160 170 6800H 6800HS 6800U 6810U 6850H 6850HS 6850U 7735H 7735HS 7735U 7736U",
        "AMD Ryzen 9 ": "6900HS 6900HX 6950H 6950HS 6980HS 6980HX",
    },
    "AMD Radeon 740M": {
        "AMD Ryzen 3 ": "205 210 7440U 8440U",
        "AMD Ryzen 5 ": "125 216 220 7540U 7545U 8540U",
        "AMD Ryzen 7 ": "155 217 7445H 7445HS",
    },
    "AMD Radeon 760M": {
        "AMD Ryzen 5 ": "224 225 230 240 7640H 7640HS 7640U 8640HS 8640U 8645HS",
        "AMD Ryzen 7 ": "165",
    },
    "AMD Radeon 780M": {
        "AMD Ryzen 7 ": "249 250 253 260 7840H 7840HS 7840U 8745H 8745HS 8840H 8840HS 8840U 8845H 8845HS",
        "AMD Ryzen 9 ": "180 270 7940H 7940HS 8945H 8945HS",
    },
    "AMD Radeon 820M": {
        "AMD Ryzen AI 5 ": "330",
    },
    "AMD Radeon 840M": {
        "AMD Ryzen AI 5 ": "340 430 435 440",
        "AMD Ryzen AI 7 ": "345 445",
    },
    "AMD Radeon 860M": {
        "AMD Ryzen AI 7 ": "350 450",
    },
    "AMD Radeon 880M": {
        "AMD Ryzen AI 7 ": "360",
        "AMD Ryzen AI 9 ": "365 465",
    },
    "AMD Radeon 890M": {
        "AMD Ryzen AI 9 HX ": "370 375 470 475",
    },
    "AMD Radeon 8040S": {
        "AMD Ryzen AI Max ": "380",
    },
    "AMD Radeon 8050S": {
        "AMD Ryzen AI Max ": "385 390 485 490",
    },
    "AMD Radeon 8060S": {
        "AMD Ryzen AI Max ": "388 392 395",
    },
    "AMD Radeon 8065S": {
        "AMD Ryzen AI Max ": "495",
    },
    "AMD Radeon HD 6380G": {
        "AMD E2-": "3000M",
    },
    "AMD Radeon HD 6480G": {
        "AMD A4-": "3300M 3305M 3310MX 3320M 3330MX",
    },
    "AMD Radeon HD 6520G": {
        "AMD A6-": "3400M 3410MX 3420M 3430MX",
    },
    "AMD Radeon HD 6620G": {
        "AMD A8-": "3500M 3510MX 3520M 3530MX 3550MX",
    },
    "AMD Radeon HD 7310": {
        "AMD E1-": "1200 1500",
    },
    "AMD Radeon HD 7340": {
        "AMD E2-": "1800 2000",
    },
    "AMD Radeon HD 7400G": {
        "AMD A4-": "4355M",
    },
    "AMD Radeon HD 7420G": {
        "AMD A4-": "4300M",
    },
    "AMD Radeon HD 7500G": {
        "AMD A6-": "4455M",
    },
    "AMD Radeon HD 7520G": {
        "AMD A6-": "4400M",
    },
    "AMD Radeon HD 7600G": {
        "AMD A8-": "4555M",
    },
    "AMD Radeon HD 7620G": {
        "AMD A10-": "4655M",
    },
    "AMD Radeon HD 7640G": {
        "AMD A8-": "4500M",
    },
    "AMD Radeon HD 7660G": {
        "AMD A10-": "4600M",
    },
    "AMD Radeon HD 8210": {
        "AMD E1-": "2100 2200",
    },
    "AMD Radeon HD 8240": {
        "AMD A4-": "3340B",
        "AMD E1-": "2500",
    },
    "AMD Radeon HD 8280": {
        "AMD E2-": "3000 3800",
    },
    "AMD Radeon HD 8310G": {
        "AMD A4-": "5145M",
    },
    "AMD Radeon HD 8330": {
        "AMD A4-": "5000 5100",
    },
    "AMD Radeon HD 8350G": {
        "AMD A4-": "5150M",
    },
    "AMD Radeon HD 8400": {
        "AMD A6-": "5200",
    },
    "AMD Radeon HD 8410G": {
        "AMD A6-": "5345M",
    },
    "AMD Radeon HD 8450G": {
        "AMD A6-": "5350M 5357M",
    },
    "AMD Radeon HD 8510G": {
        "AMD A8-": "5545M",
    },
    "AMD Radeon HD 8550G": {
        "AMD A8-": "5550M 5557M",
    },
    "AMD Radeon HD 8610G": {
        "AMD A10-": "5745M",
    },
    "AMD Radeon HD 8650G": {
        "AMD A10-": "5750M 5757M",
    },
    "AMD Radeon R2 Graphics": {
        "AMD E1-": "6010 6015 7010",
        "AMD E2-": "6110 7015 7110 9000 9000E 9010",
    },
    "AMD Radeon R3 Graphics": {
        "AMD A4-": "6210 6250J 7210 9120 9120E 9125",
    },
    "AMD Radeon R4 Graphics": {
        "AMD A4-": "3350B 9120C",
        "AMD A6-": "6310 7000 7050B 7310 9200 9200E 9210 9220 9220E 9225",
    },
    "AMD Radeon R5 Graphics": {
        "AMD A4-": "4350B 5350B",
        "AMD A6-": "7350B 8350B 8500B 8500P 8530B 9220C 9500B",
        "AMD A8-": "6410 7100 7150B 7200P 7410 9600B 9630B",
        "AMD A9-": "9400 9410 9420 9420E 9425 9430",
        "AMD A10-": "8730B 9600P 9620P 9630P",
    },
    "AMD Radeon R6 Graphics": {
        "AMD A8-": "8600B 8600P",
        "AMD A10-": "7300 7350B 7400P 8700B 8700P",
    },
    "AMD Radeon R7 Graphics": {
        "AMD A10-": "9700B 9730B",
        "AMD A12-": "8800B 8830B 9700P 9720P 9730P 9800B 9830B",
    },
    "AMD Radeon R8 Graphics": {
        "AMD A10-": "8780P",
    },
    "AMD Radeon Vega 2 Graphics": {
        "AMD Athlon Silver ": "3050C 3050U",
    },
    "AMD Radeon Vega 3 Graphics": {
        "AMD Athlon ": "200U 300U",
        "AMD Athlon Gold ": "3150C 3150U",
        "AMD Athlon Silver ": "3050E",
        "AMD Ryzen 3 ": "2200U 3200U 3250C 3250U 5125C",
    },
    "AMD Radeon Vega 5 Graphics": {
        "AMD Ryzen 3 ": "4300U 4450U",
    },
    "AMD Radeon Vega 6 Graphics": {
        "AMD Ryzen 3 ": "2300U 3300U 3350U 5300U 5400U 5425U 5450U 5475U 7330U",
        "AMD Ryzen 5 ": "4500U 4600H 4600HS 4600U 4650U 5500H 5560U",
    },
    "AMD Radeon Vega 7 Graphics": {
        "AMD Ryzen 5 ": "4680U 5500U 5600H 5600HS 5600U 5625U 5650U 5675U 7430U 7530U",
        "AMD Ryzen 7 ": "4700U 4750U 4800H 4800HS",
    },
    "AMD Radeon Vega 8 Graphics": {
        "AMD Ryzen 5 ": "2500U 2600H 3450U 3500C 3500U 3501U 3550H",
        "AMD Ryzen 7 ": "4800U 4980U 5700U 5800H 5800HS 5800U 5825C 5825U 5850U 5875U 7730U",
        "AMD Ryzen 9 ": "4900H 4900HS 5900H 5900HS 5900HX 5980HS 5980HX",
    },
    "AMD Radeon Vega 9 Graphics": {
        "AMD Ryzen 5 ": "3580U",
    },
    "AMD Radeon Vega 10 Graphics": {
        "AMD Ryzen 7 ": "2700U 3700C 3700U 3750H",
    },
    "AMD Radeon Vega 11 Graphics": {
        "AMD Ryzen 7 ": "2800H 3780U",
    },
    "Intel Arc 130T": {
        "Intel Core Ultra 5 ": "225H",
    },
    "Intel Arc 130V": {
        "Intel Core Ultra 5 ": "226V 228V 236V 238V",
    },
    "Intel Arc 140T": {
        "Intel Core Ultra 5 ": "235H",
        "Intel Core Ultra 7 ": "255H 265H",
        "Intel Core Ultra 9 ": "285H",
    },
    "Intel Arc 140V": {
        "Intel Core Ultra 7 ": "256V 258V 266V 268V",
        "Intel Core Ultra 9 ": "288V",
    },
    "Intel Arc B370": {
        "Intel Core Ultra 5 ": "338H",
    },
    "Intel Arc B390": {
        "Intel Core Ultra X7 ": "358H 368H",
        "Intel Core Ultra X9 ": "378H 388H",
    },
    "Intel Arc Graphics": {
        "Intel Core Ultra 5 ": "125H 135H",
        "Intel Core Ultra 7 ": "155H 165H",
        "Intel Core Ultra 9 ": "185H",
    },
    "Intel Graphics 1Xe3": {
        "Intel Core 3 ": "300 304 305",
    },
    "Intel Graphics 2Xe3": {
        "Intel Core 5 ": "315 320 330",
        "Intel Core 7 ": "350 360",
        "Intel Core Ultra 5 ": "322 332",
    },
    "Intel Graphics 3Xe": {
        "Intel Core Ultra 5 ": "115U 235HX 245HX",
        "Intel Core Ultra 7 ": "245HX",
    },
    "Intel Graphics 4Xe": {
        "Intel Core Ultra 5 ": "125U 134U 135U 225U 235U",
        "Intel Core Ultra 7 ": "155U 164U 165U 251HX 255HX 255U 265HX 265U 270HX",
        "Intel Core Ultra 9 ": "275HX 285HX 290HX",
    },
    "Intel Graphics 4Xe3": {
        "Intel Core Ultra 5 ": "325 335 336H",
        "Intel Core Ultra 7 ": "355 356H 365 366H",
        "Intel Core Ultra 9 ": "386H",
    },
    "Intel HD Graphics": {
        "Intel Celeron ": (
            "807UE B810E 827E 847E 927UE 1000M 1005M 1007U 1017U 1019Y 1020E 1020M 1037U 1047UE 2000E 2002E N2805 "
            "N2806 N2807 N2808 N2810 N2815 N2820 N2830 N2840 N2910 N2920 N2930 N2940 2950M 2955U 2957U 2961Y "
            "2970M 2980U 2981U N3000 N3050 N3150 3205U 3215U 3755U 3765U"
        ),
        "Intel Core i3-": "330M 330UM 350M 370M 380M 380UM 390M",
        "Intel Core i5-": "430M 430UM 450M 460M 470UM 480M 520M 520UM 540M 540UM 560M 560UM 580M",
        "Intel Core i7-": "620LM 620M 620UM 640LM 640M 640UM 660LM 660UM 680UM",
        "Intel Pentium ": (
            "2020M 2030M 2117U 2127U 2129Y N3510 N3520 N3530 N3540 3550M 3556U 3558U 3560M 3560Y 3561Y N3700 "
            "3805U 3825U"
        ),
    },
    "Intel HD Graphics 400": {
        "Intel Celeron ": "N3010 N3060 N3160",
    },
    "Intel HD Graphics 405": {
        "Intel Pentium ": "N3710",
    },
    "Intel HD Graphics 500": {
        "Intel Celeron ": "N3350 N3450",
    },
    "Intel HD Graphics 505": {
        "Intel Pentium ": "N4200",
    },
    "Intel HD Graphics 510": {
        "Intel Celeron ": "3855U G3900E G3902E 3955U",
        "Intel Core i5-": "6198DU",
        "Intel Core i7-": "6498DU",
        "Intel Pentium ": "4405U",
    },
    "Intel HD Graphics 515": {
        "Intel Core m3-": "6Y30",
        "Intel Core m5-": "6Y54 6Y57",
        "Intel Core m7-": "6Y75",
        "Intel Pentium ": "4405Y",
    },
    "Intel HD Graphics 520": {
        "Intel Core i3-": "6006U 6100U",
        "Intel Core i5-": "6200U 6300U",
        "Intel Core i7-": "6500U 6600U",
    },
    "Intel HD Graphics 530": {
        "Intel Core i3-": "6100H",
        "Intel Core i5-": "6300HQ 6440EQ 6440HQ 6442EQ",
        "Intel Core i7-": "6700HQ 6820EQ 6820HK 6820HQ 6822EQ 6920HQ",
        "Intel Xeon ": "E3-1505MV5 E3-1535MV5",
    },
    "Intel HD Graphics 610": {
        "Intel Celeron ": "3865U 3867U G3930E 3965U",
        "Intel Pentium ": "4415U 4417U",
    },
    "Intel HD Graphics 615": {
        "Intel Celeron ": "3965Y",
        "Intel Core m3-": "7Y30 7Y32",
        "Intel Core m5-": "7Y54",
        "Intel Pentium ": "4410Y 4415Y 4425Y",
    },
    "Intel HD Graphics 620": {
        "Intel Core i3-": "7020U 7100U 7130U",
        "Intel Core i5-": "7200U 7300U",
        "Intel Core i7-": "7500U 7600U",
    },
    "Intel HD Graphics 630": {
        "Intel Core i3-": "7100H",
        "Intel Core i5-": "7300HQ 7440EQ 7440HQ 7442EQ",
        "Intel Core i7-": "7700HQ 7820EQ 7820HK 7820HQ 7920HQ",
        "Intel Xeon ": "E3-1505MV6 E3-1535MV6",
    },
    "Intel HD Graphics 3000": {
        "Intel Core i3-": (
            "2308M 2310M 2312M 2328M 2330M 2332M 2340UE 2348M 2350M 2357M 2365M 2367M 2370M 2375M 2377M"
        ),
        "Intel Core i5-": "2410M 2415M 2430M 2435M 2450M 2467M 2520M 2537M 2540M 2557M 2560M",
        "Intel Core i7-": (
            "2610UE 2617M 2620M 2629M 2630QM 2630UM 2635QM 2637M 2640M 2649M 2655LE 2657M 2670QM 2675QM 2677M "
            "2710QE 2715QE 2720QM 2760QM 2820QM 2840QM 2860QM 2920XM 2960XM"
        ),
    },
    "Intel HD Graphics 4000": {
        "Intel Core i3-": "3110M 3120M 3130M 3217U 3217UE 3227U 3229Y",
        "Intel Core i5-": "3210M 3230M 3317U 3320M 3337U 3339Y 3340M 3360M 3380M 3427U 3437U 3439Y",
        "Intel Core i7-": (
            "3517U 3517UE 3520M 3537U 3540M 3555LE 3610QE 3610QM 3612QE 3612QM 3615QE 3615QM 3630QM 3632QM 3635QM "
            "3667U 3687U 3689Y 3720QM 3740QM 3820QM 3840QM 3920XM 3940XM"
        ),
    },
    "Intel HD Graphics 4200": {
        "Intel Core i3-": "4010Y 4012Y 4020Y 4030Y",
        "Intel Core i5-": "4200Y 4202Y 4210Y 4220Y 4300Y 4302Y",
        "Intel Core i7-": "4610Y",
    },
    "Intel HD Graphics 4400": {
        "Intel Core i3-": "4005U 4010U 4025U 4030U 4100U 4110U 4120U",
        "Intel Core i5-": "4200U 4210U 4230U 4300U 4310U",
        "Intel Core i7-": "4500U 4510U 4560U 4600U",
    },
    "Intel HD Graphics 4600": {
        "Intel Core i3-": "4000M 4010M 4100M 4110M",
        "Intel Core i5-": "4200H 4200M 4210H 4210M 4300M 4310M 4330M 4340M",
        "Intel Core i7-": (
            "4600M 4610M 4700EQ 4700HQ 4700MQ 4702HQ 4702MQ 4710HQ 4710MQ 4712HQ 4712MQ 4720HQ 4722HQ 4800MQ "
            "4810MQ 4900MQ 4910MQ 4930MX 4940MX"
        ),
    },
    "Intel HD Graphics 5000": {
        "Intel Core i5-": "4250U 4260U 4350U 4360U",
        "Intel Core i7-": "4550U 4650U",
    },
    "Intel HD Graphics 5300": {
        "Intel Core m-": "5Y10 5Y10A 5Y10C 5Y31 5Y51 5Y70 5Y71",
    },
    "Intel HD Graphics 5500": {
        "Intel Core i3-": "5005U 5010U 5015U 5020U",
        "Intel Core i5-": "5200U 5300U",
        "Intel Core i7-": "5500U 5600U",
    },
    "Intel HD Graphics 5600": {
        "Intel Core i7-": "5700EQ 5700HQ",
    },
    "Intel HD Graphics 6000": {
        "Intel Core i5-": "5250U 5350U",
        "Intel Core i7-": "5550U 5650U",
    },
    "Intel Iris Graphics 540": {
        "Intel Core i5-": "6260U 6360U",
        "Intel Core i7-": "6560U 6650U 6660U",
    },
    "Intel Iris Graphics 550": {
        "Intel Core i3-": "6157U 6167U",
        "Intel Core i5-": "6267U 6287U",
        "Intel Core i7-": "6567U",
    },
    "Intel Iris Graphics 5100": {
        "Intel Core i3-": "4158U",
        "Intel Core i5-": "4258U 4278U 4288U 4308U",
        "Intel Core i7-": "4558U 4578U",
    },
    "Intel Iris Graphics 6100": {
        "Intel Core i3-": "5157U",
        "Intel Core i5-": "5257U 5287U",
        "Intel Core i7-": "5557U",
    },
    "Intel Iris Plus Graphics": {
        "Intel Core i3-": "1000G4 1000NG4",
        "Intel Core i5-": "1030G4 1030G7 1030NG7 1035G4 1035G7 1038NG7",
        "Intel Core i7-": "1060G7 1060NG7 1065G7 1068G7 1068NG7",
    },
    "Intel Iris Plus Graphics 640": {
        "Intel Core i5-": "7260U 7360U",
        "Intel Core i7-": "7560U 7660U",
    },
    "Intel Iris Plus Graphics 645": {
        "Intel Core i5-": "8257U",
        "Intel Core i7-": "8557U",
    },
    "Intel Iris Plus Graphics 650": {
        "Intel Core i3-": "7167U",
        "Intel Core i5-": "7267U 7287U",
        "Intel Core i7-": "7567U",
    },
    "Intel Iris Plus Graphics 655": {
        "Intel Core i3-": "8109U",
        "Intel Core i5-": "8259U 8269U 8279U",
        "Intel Core i7-": "8559U 8569U",
    },
    "Intel Iris Pro Graphics 580": {
        "Intel Core i5-": "6350HQ",
        "Intel Core i7-": "6770HQ 6870HQ 6970HQ",
        "Intel Xeon ": "E3-1515MV5 E3-1545MV5 E3-1575MV5",
    },
    "Intel Iris Pro Graphics 5200": {
        "Intel Core i7-": "4750HQ 4760HQ 4770HQ 4850EQ 4850HQ 4860EQ 4860HQ 4870HQ 4950HQ 4960HQ 4980HQ",
    },
    "Intel Iris Pro Graphics 6200": {
        "Intel Core i5-": "5350H",
        "Intel Core i7-": "5750HQ 5850EQ 5850HQ 5950HQ",
    },
    "Intel Iris Xe Graphics": {
        "Intel Core 5 ": "120U 220H 220U",
        "Intel Core 7 ": "150U 250H 250U",
        "Intel Core 9 ": "270H",
        "Intel Core i5-": (
            "1130G7 1135G7 1140G7 1145G7 1155G7 1230U 1235U 1240P 1240U 1245U 1245UE 1250P 1334U 1335U 1335UE "
            "1340P 1345U 1345UE 1350P 11300H 11320H 12500H 12600H 13500H 13505H 13600H"
        ),
        "Intel Core i7-": (
            "1160G7 1165G7 1180G7 1185G7 1195G7 1250U 1255U 1260P 1260U 1265U 1265UE 1270P 1280P 1355U 1360P "
            "1365U 1365UE 1370P 11370H 11375H 11390H 12700H 12800H 13700H 13705H 13800H"
        ),
        "Intel Core i9-": "12900H 12900HK 13900H 13900HK 13905H",
    },
    "Intel UHD Graphics 16EU": {
        "Intel Core i3-": "11100B",
        "Intel Core i5-": "11260H 11400H 12450HX 13450HX 14450HX",
        "Intel Core i7-": "13650HX 14650HX",
    },
    "Intel UHD Graphics 32EU": {
        "Intel Core i5-": "11500B 11500H 12600HX 13500HX 13600HX 14500HX",
        "Intel Core i7-": "11600H 11700B 11800H 11850H 12650HX 12800HX 12850HX 13645HX 13700HX 13850HX 14700HX",
        "Intel Core i9-": "11900H 11950H 11980HK 12900HX 12950HX 13900HX 13950HX 13980HX 14900HX",
        "Intel Xeon ": "W-11855M W-11955M",
    },
    "Intel UHD Graphics 48EU": {
        "Intel Celeron ": "6305E 7305E 7305L",
        "Intel Core 5 ": "210H",
        "Intel Core i3-": "1110G4 1115G4 1120G4 1125G4",
        "Intel Core i5-": "12450H 13420H",
        "Intel Pentium ": "7505",
    },
    "Intel UHD Graphics 64EU": {
        "Intel Core 3 ": "100U",
        "Intel Core 7 ": "240H",
        "Intel Core i3-": "1210U 1215U 1215UE 1220P 1305U 1315U 1315UE",
        "Intel Core i7-": "12650H 13620H",
    },
    "Intel UHD Graphics G1": {
        "Intel Core i3-": "1000G1 1005G1 1025G1",
        "Intel Core i5-": "1035G1",
    },
    "Intel UHD Graphics N-series": {
        "Intel ": "N50 N95 N97 N100 N150 N200",
        "Intel Celeron ": "N4500 N4505 N5100 N5105 N6210 N6211",
        "Intel Pentium ": "N6000 N6005 N6415",
    },
    "Intel UHD Graphics N-series 32EU": {
        "Intel ": "N250",
        "Intel Core 3 ": "N350 N355",
        "Intel Core i3-": "N300 N305",
    },
    "Intel UHD Graphics 600": {
        "Intel Celeron ": "N4000 N4020 N4100 N4120",
    },
    "Intel UHD Graphics 605": {
        "Intel Pentium ": "N5000 N5030",
    },
    "Intel UHD Graphics 610": {
        "Intel Celeron ": "4205U 4305U G4930E G4932E 5205U 5305U G5900E",
        "Intel Pentium ": "5405U G6400E 6405U",
    },
    "Intel UHD Graphics 615": {
        "Intel Core i3-": "10100Y",
        "Intel Core i5-": "8200Y",
        "Intel Core i7-": "8500Y",
        "Intel Core m3-": "8100Y",
        "Intel Pentium ": "6500Y",
    },
    "Intel UHD Graphics 617": {
        "Intel Core i5-": "8210Y 8310Y",
    },
    "Intel UHD Graphics 620": {
        "Intel Celeron ": "4305UE",
        "Intel Core i3-": "8130U 8140U 8145U 8145UE 10110U 10110Y",
        "Intel Core i5-": "8250U 8260U 8265U 8350U 8365U 8365UE 10210U 10210Y 10310U 10310Y",
        "Intel Core i7-": "8550U 8560U 8565U 8650U 8665U 8665UE 10510U 10510Y 10610U 10710U 10810U",
    },
    "Intel UHD Graphics 630": {
        "Intel Core i3-": "8100B 8100H",
        "Intel Core i5-": "8300H 8400B 8400H 8500B 9300H 9400H 10200H 10300H 10400H 10500H",
        "Intel Core i7-": "8700B 8750H 8850H 9750H 9850H 10750H 10850H 10870H 10875H",
        "Intel Core i9-": "8950HK 9880H 9900B 9980HK 10880H 10885H 10980HK",
        "Intel Pentium ": "G5600E",
        "Intel Xeon ": "W-10855M W-10885M",
    },
    "Intel UHD Graphics 710": {
        "Intel Celeron ": "G6900E",
        "Intel Pentium ": "G7400E",
    },
    "Qualcomm Adreno X1-45": {
        "Qualcomm Snapdragon ": "X",
        "Qualcomm Snapdragon X ": "X1-26-100 X1-26-101",
        "Qualcomm Snapdragon X Plus ": "X1P-42-100 X1P-46-100",
    },
    "Qualcomm Adreno X1-85": {
        "Qualcomm Snapdragon X ": "Elite",
        "Qualcomm Snapdragon X Elite ": "X1E-78-100 X1E-80-100 X1E-84-100",
        "Qualcomm Snapdragon X Plus ": "X1P-64-100 X1P-66-100",
    },
    "Qualcomm Adreno X2-45": {
        "Qualcomm Snapdragon X2 ": "Plus",
        "Qualcomm Snapdragon X2 Plus ": "X2P-42-100 X2P-64-100",
    },
    "Qualcomm Adreno X2-85": {
        "Qualcomm Snapdragon X2 Elite ": "X2E-78-100 X2E-80-100 X2E-84-100",
    },
    "Qualcomm Adreno X2-90": {
        "Qualcomm Snapdragon X2 Elite ": "X2E-88-100 X2E-90-100 X2E-94-100 X2E-96-100",
    },
    NO_GRAPHICS: {
        "AMD Ryzen 5 ": "7235HS",
        "AMD Ryzen 7 ": "7435H 7435HS",
        "Intel Core 5 ": "205H",
        "Intel Core 7 ": "230H",
        "Intel Core i3-": "8121U",
        "Intel Core i5-": "8305G 9300HF 10300HF",
        "Intel Core i7-": "720QM 740QM 820QM 840QM 920XM 940XM 8705G 8706G 8709G 8809G 9750HF",
    },
}

#: {CPU: its graphics}, both named as the Spec Normalizer names them.
GRAPHICS_OF = {
    start + model: graphics
    for graphics, cpus in _TABLE.items()
    for start, models in cpus.items()
    for model in models.split()
}
_BY_KEY = {benchmark_key("cpu", cpu): graphics for cpu, graphics in GRAPHICS_OF.items()}

#: Endings that say a chip has no graphics: "Ryzen 5 5600X", "i7-9700F".
_WITHOUT_RE = re.compile(r"\dxt?$|f$")


def built_in_graphics(cpu: str) -> str | None:
    """The graphics built into ``cpu``, a name as the Spec Normalizer gives it.

    None when it has none, or when the table does not know. An ad may leave out
    the CPU's ending or get it wrong ("i5-1235", "i7-7700QH"): that is the
    listed chip its CPU score comes from. With the wrong tier ("i7-7200U") it
    is the chip of that number, if they all have the same graphics.
    """
    key = benchmark_key("cpu", cpu) or ""
    number, tiers = ([], []) if _WITHOUT_RE.search(key) else misnamed_keys(key)
    for k in (*lookup_keys("cpu", key), *number):
        if k in _BY_KEY:
            return _BY_KEY[k] or None
    other_tiers = {_BY_KEY[k] for k in tiers if k in _BY_KEY}
    return (other_tiers.pop() or None) if len(other_tiers) == 1 else None
