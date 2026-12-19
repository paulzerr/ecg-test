#pragma once
#include "checked_board.h"

class PolarBoard : public CheckedBoard
{
public:
    explicit PolarBoard (BrainFlowInputParams params) : CheckedBoard (params, true) {}
};
