# Run in a new Vivado batch session with a verified implemented checkpoint.
# Output must be a new directory. On error the incomplete folder is retained.
if {[llength $argv] != 2} {
    error "Supply a routed DCP and a new output directory"
}
lassign $argv dcp dest
set dcp [file normalize $dcp]
set dest [file normalize $dest]
if {![file isfile $dcp] || [file exists $dest]} {
    error "Missing routed checkpoint or output already exists"
}

proc emit_ddr_capture {dcp dest} {
    set part [get_property PART [current_design]]
    if {$part ne "xc7v2000tflg1925-1"} {
        error "Unexpected FPGA part $part"
    }
    file mkdir $dest
    set context [open [file join $dest environment.txt] {WRONLY CREAT EXCL}]
    try {
        puts $context "version [version -short]"
        puts $context "design [current_design] part $part"
        puts $context "checkpoint $dcp"
    } finally {
        close $context
    }
    report_route_status -file [file join $dest routed-status.rpt]
    report_io -file [file join $dest routed-io.rpt]
    set fp [open [file join $dest ports.tsv] {WRONLY CREAT EXCL}]
    try {
        puts $fp [join {port direction package_pin io_standard diff_partner_pin bank min_package_delay_fs max_package_delay_fs} "\t"]
        set count 0
        foreach port [lsort -dictionary [get_ports -quiet {ddr3_*}]] {
            set pin [get_property PACKAGE_PIN $port]
            set ball [get_package_pins -quiet $pin]
            if {$pin eq "" || [llength $ball] != 1} {
                error "Unresolved physical pin for $port"
            }
            set row [list $port [get_property DIRECTION $port] $pin [get_property IOSTANDARD $port]]
            foreach key {DIFF_PAIR_PIN BANK MIN_DELAY MAX_DELAY} {
                lappend row [get_property -quiet $key $ball]
            }
            puts $fp [join $row "\t"]
            incr count
        }
        if {!$count} {error "No DDR3 ports found"}
    } finally {
        close $fp
    }
    write_ibis [file join $dest capture.ibs]
}

open_checkpoint $dcp
try {
    emit_ddr_capture $dcp $dest
} finally {
    close_design
}
